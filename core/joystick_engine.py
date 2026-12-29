"""Followspot Joystick Engine with 40Hz eased kinematics, multi-controller support,
cue arming / manual override locking, Hot Strobe restore, and Web Remote / Pi ingestion.
"""

from __future__ import annotations

import copy
import math
import os
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

try:
    os.environ.setdefault("SDL_JOYSTICK_ALLOW_BACKGROUND_EVENTS", "1")
    import pygame  # type: ignore[import-untyped]
except Exception:  # pragma: no cover - optional fallback when pygame-ce missing
    pygame = None  # type: ignore[assignment]

from core.artnet import ArtNetEngine
from core.show_model import Show


@dataclass
class DetectedController:
    """Metadata and snapshot of a locally connected USB/Bluetooth game controller."""

    index: int
    device_id: str
    name: str
    guid: str
    num_axes: int
    num_buttons: int
    num_hats: int


@dataclass
class JoystickSlotRuntime:
    """Live per-slot state for followspot tracking, button edges, and DMX overrides."""

    slot_id: str
    manual_override: bool = False
    parked: bool = False
    active_control: bool = False
    pan_f: float = 32768.0
    tilt_f: float = 16384.0
    vel_pan: float = 0.0
    vel_tilt: float = 0.0
    raw_pan: float = 0.0
    raw_tilt: float = 0.0
    shaped_pan: float = 0.0
    shaped_tilt: float = 0.0
    fine_held: bool = False
    boost_held: bool = False
    hot_strobe_active: bool = False
    hot_strobe_prev_dimmer: int | None = None
    hot_strobe_prev_rgbwauv: list[int] | None = None
    dimmer_override: int | None = None
    trigger_dimmer_active: bool = False
    color_step_idx: int = 0
    color_active_override: dict[str, Any] | None = None
    gobo_step_idx: int = 0
    extra_overrides: dict[str, int] = field(default_factory=dict)  # role -> val
    raw_channel_overrides: dict[str, int] = field(default_factory=dict)  # str(offset) -> val
    zoom_val: float | None = None
    focus_val: float | None = None
    live_slider_params: set[str] = field(default_factory=set)
    axis_riding: set[str] = field(default_factory=set)
    axis_rest_baseline: dict[int, float] = field(default_factory=dict)
    axis_seen_min: dict[int, float] = field(default_factory=dict)
    param_fades: dict[str, dict[str, Any]] = field(default_factory=dict)
    hold_prev_values: dict[str, Any] = field(default_factory=dict)
    toggle_prev_values: dict[str, Any] = field(default_factory=dict)
    prev_pressed: set[str] = field(default_factory=set)
    # Web Remote / Raspberry Pi HTML5 Gamepad + touch ingestion
    web_last_ts: float = 0.0
    web_source_label: str = ""
    web_axes: dict[int, float] = field(default_factory=dict)
    web_pressed: set[str] = field(default_factory=set)
    web_custom_pressed: set[str] = field(default_factory=set)
    web_pending_presses: set[str] = field(default_factory=set)
    web_touch_xy: tuple[float, float] | None = None
    web_abs_xy: tuple[float, float] | None = None
    web_hold_strobe: bool = False
    web_fine: bool = False
    web_fast: bool = False


WEB_REMOTE_DEVICE_ID = "web_remote"


class JoystickEngine:
    """Polls local controllers + Web Remote inputs and feeds eased followspot DMX to ArtNet."""

    WEB_WATCHDOG_S = 0.28

    def __init__(
        self,
        artnet: ArtNetEngine | None = None,
        on_cue_go: Callable[[], None] | None = None,
        on_cue_stop: Callable[[], None] | None = None,
        on_status_changed: Callable[[], None] | None = None,
        on_parameter_lookup: Callable[[str], int | None] | None = None,
    ) -> None:
        self._artnet = artnet
        self._on_cue_go = on_cue_go
        self._on_cue_stop = on_cue_stop
        self._on_status_changed = on_status_changed
        self._on_parameter_lookup = on_parameter_lookup
        self._show: Show | None = None
        self._cue_armed: bool = False
        self._armed_cue_id: str | None = None
        self._runtimes: dict[str, JoystickSlotRuntime] = {}
        self._sdl_ready: bool = False
        self._joysticks: dict[int, Any] = {}
        self._devices: list[DetectedController] = []
        self._last_tick_ns: int = time.monotonic_ns()
        self._learn_callback: Callable[[str, str, str], None] | None = None
        self._learn_baseline_pressed: dict[int, set[str]] = {}
        self._learn_baseline_axes: dict[int, dict[int, float]] = {}
        self._fade_lock = threading.RLock()
        if self._artnet is not None and hasattr(self._artnet, "set_pre_frame_callback"):
            self._artnet.set_pre_frame_callback(self.advance_fades_at)

    @property
    def cue_armed(self) -> bool:
        """True while the active show cue sequence has armed followspot joystick control."""
        return self._cue_armed

    @property
    def armed_cue_id(self) -> str | None:
        return self._armed_cue_id

    @property
    def has_manual_override(self) -> bool:
        return any(rt.manual_override for rt in self._runtimes.values())

    @property
    def any_active(self) -> bool:
        return any(rt.active_control for rt in self._runtimes.values())

    @property
    def pygame_available(self) -> bool:
        return pygame is not None

    def set_callbacks(
        self,
        on_cue_go: Callable[[], None] | None = None,
        on_cue_stop: Callable[[], None] | None = None,
        on_status_changed: Callable[[], None] | None = None,
        on_parameter_lookup: Callable[[str], int | None] | None = None,
    ) -> None:
        if on_cue_go is not None:
            self._on_cue_go = on_cue_go
        if on_cue_stop is not None:
            self._on_cue_stop = on_cue_stop
        if on_status_changed is not None:
            self._on_status_changed = on_status_changed
        if on_parameter_lookup is not None:
            self._on_parameter_lookup = on_parameter_lookup

    def configure_from_show(self, show: Show) -> None:
        self._show = show
        valid_ids = {str(s.get("id", "")) for s in (show.joystick_slots or []) if isinstance(s, dict)}
        for sid in list(self._runtimes.keys()):
            if sid not in valid_ids:
                rt = self._runtimes.pop(sid)
                if rt.active_control:
                    self._clear_slot_dmx_by_show(show, sid)
        for s in show.joystick_slots or []:
            if isinstance(s, dict) and s.get("id"):
                self.runtime_for(str(s["id"]))

    def runtime_for(self, slot_id: str) -> JoystickSlotRuntime:
        if slot_id not in self._runtimes:
            self._runtimes[slot_id] = JoystickSlotRuntime(slot_id=slot_id)
        return self._runtimes[slot_id]

    def init_hardware(self) -> bool:
        """Lazily initialize SDL joystick subsystem without touching audio or creating windows."""
        if pygame is None:
            return False
        if self._sdl_ready:
            return True
        try:
            os.environ.setdefault("SDL_VIDEODRIVER", "dummy")
            os.environ.setdefault("SDL_JOYSTICK_ALLOW_BACKGROUND_EVENTS", "1")
            if not pygame.display.get_init():
                pygame.display.init()
            if not pygame.joystick.get_init():
                pygame.joystick.init()
            self._sdl_ready = True
            self.refresh_devices()
            return True
        except Exception:
            self._sdl_ready = False
            return False

    def refresh_devices(self) -> list[DetectedController]:
        """Scan currently attached SDL joysticks/gamepads and update cached list."""
        if not self.init_hardware():
            self._devices = []
            return []
        try:
            pygame.event.pump()
            count = int(pygame.joystick.get_count())
        except Exception:
            self._devices = []
            return []

        devices: list[DetectedController] = []
        active_indices: set[int] = set()
        for idx in range(count):
            try:
                js = self._joysticks.get(idx)
                if js is None or not js.get_init():
                    js = pygame.joystick.Joystick(idx)
                    js.init()
                    self._joysticks[idx] = js
                name = str(js.get_name() or f"Controller {idx}")
                guid = str(js.get_guid() or f"idx-{idx}") if hasattr(js, "get_guid") else f"idx-{idx}"
                dev_id = f"{name}#{guid[:8]}:{idx}"
                devices.append(
                    DetectedController(
                        index=idx,
                        device_id=dev_id,
                        name=name,
                        guid=guid,
                        num_axes=int(js.get_numaxes()),
                        num_buttons=int(js.get_numbuttons()),
                        num_hats=int(js.get_numhats()),
                    )
                )
                active_indices.add(idx)
            except Exception:
                continue

        for stale in list(self._joysticks.keys()):
            if stale not in active_indices:
                self._joysticks.pop(stale, None)
        self._devices = devices
        return list(devices)

    def get_devices(self) -> list[DetectedController]:
        return list(self._devices)

    def _clear_slot_dmx_by_show(self, show: Show | None, slot_id: str) -> None:
        if self._artnet is None or show is None:
            return
        for s in show.joystick_slots or []:
            if str(s.get("id")) == slot_id:
                for ch_num in self.resolve_slot_channels(s, show):
                    self._artnet.set_followspot_override(ch_num, None)

    def resolve_slot_channels(self, slot: dict[str, Any], show: Show | None = None) -> list[int]:
        sh = show or self._show
        if sh is None:
            return []
        gid = slot.get("target_group_id")
        if gid:
            for grp in sh.fixture_groups:
                if grp.id == gid:
                    return list(grp.channel_nums)
        ch = slot.get("target_channel_num")
        if ch is not None:
            return [int(ch)]
        return []

    def apply_cue_armed(self, armed: bool, cue_id: str | None = None) -> None:
        """Arm or disarm cue-driven followspot control when a LightCue runs."""
        self._cue_armed = bool(armed)
        self._armed_cue_id = cue_id if self._cue_armed else None
        self._sync_slot_activation()
        if self._on_status_changed is not None:
            self._on_status_changed()

    def apply_cue_joystick_mode(self, mode: str, cue_id: str | None = None) -> None:
        """Backward-compatible wrapper mapping 'arm'/'disarm' to apply_cue_armed."""
        norm = str(mode or "inherit").lower()
        if norm in ("arm", "disarm"):
            self.apply_cue_armed(norm == "arm", cue_id=cue_id)

    def on_panic(self) -> None:
        """Disarm cue-driven joystick slots on Panic (manual Override stays sticky)."""
        self._cue_armed = False
        self._armed_cue_id = None
        self._sync_slot_activation()
        if self._on_status_changed is not None:
            self._on_status_changed()

    def set_manual_override(self, slot_id: str, enabled: bool) -> None:
        """Explicitly engage/release Joystick Override lock for a slot."""
        rt = self.runtime_for(slot_id)
        rt.manual_override = bool(enabled)
        self._sync_slot_activation()
        if self._on_status_changed is not None:
            self._on_status_changed()

    def set_all_manual_override(self, enabled: bool) -> None:
        """Engage/release Override on all configured slots (or slot 0)."""
        if self._show is not None:
            for s in self._show.joystick_slots or []:
                sid = str(s.get("id", ""))
                if sid:
                    self.runtime_for(sid).manual_override = bool(enabled)
        self._sync_slot_activation()
        if self._on_status_changed is not None:
            self._on_status_changed()

    def _sync_slot_activation(self) -> None:
        if self._show is None:
            return
        for s in self._show.joystick_slots or []:
            sid = str(s.get("id", ""))
            if not sid:
                continue
            rt = self.runtime_for(sid)
            should_be_active = bool(s.get("enabled", True)) and (self._cue_armed or rt.manual_override)
            if should_be_active and not rt.active_control:
                # Seed seamlessly from current Art-Net pan/tilt so beam does not jump
                channels = self.resolve_slot_channels(s)
                if channels and self._artnet is not None:
                    pan, tilt = self._artnet.get_fixture_current_pan_tilt(channels[0])
                    rt.pan_f = float(pan)
                    rt.tilt_f = float(tilt)
                rt.vel_pan = 0.0
                rt.vel_tilt = 0.0
                rt.active_control = True
            elif not should_be_active and rt.active_control:
                rt.active_control = False
                rt.vel_pan = 0.0
                rt.vel_tilt = 0.0
                rt.hot_strobe_active = False
                rt.dimmer_override = None
                rt.trigger_dimmer_active = False
                rt.color_active_override = None
                rt.extra_overrides.clear()
                rt.raw_channel_overrides.clear()
                rt.live_slider_params.clear()
                rt.axis_riding.clear()
                rt.param_fades.clear()
                rt.hold_prev_values.clear()
                rt.toggle_prev_values.clear()
                if self._artnet is not None:
                    for ch_num in self.resolve_slot_channels(s):
                        self._artnet.set_followspot_override(ch_num, None)

    def start_learn(self, callback: Callable[[str, str, str], None] | None) -> None:
        """Capture the next pressed button, hat, or moved trigger across connected devices."""
        self._learn_callback = callback
        self._learn_baseline_pressed.clear()
        self._learn_baseline_axes.clear()
        if callback is None:
            return
        for dev in self._devices:
            axes, pressed = self._read_pygame_device(dev.index)
            self._learn_baseline_pressed[dev.index] = pressed
            self._learn_baseline_axes[dev.index] = axes

    def calibrate_rest_zero(self, slot_id: str) -> tuple[float, float] | None:
        """Sample resting Pan/Tilt axis offsets for slot_id to eliminate center drift."""
        if self._show is None:
            return None
        slot = next((s for s in self._show.joystick_slots if str(s.get("id")) == slot_id), None)
        if slot is None:
            return None
        axes, _pressed = self._read_slot_inputs(slot, self.runtime_for(slot_id), time.monotonic())
        pan_axis = int(slot.get("pan_axis", 0) or 0)
        tilt_axis = int(slot.get("tilt_axis", 1) or 1)
        px = float(axes.get(pan_axis, 0.0))
        py = float(axes.get(tilt_axis, 0.0))
        slot["pan_offset_bias"] = round(px, 4)
        slot["tilt_offset_bias"] = round(py, 4)
        drift = max(abs(px), abs(py))
        if drift + 0.04 > float(slot.get("deadzone", 0.10)):
            slot["deadzone"] = round(min(0.35, drift + 0.05), 3)
        return px, py

    def ingest_web_input(
        self,
        slot_id: str,
        *,
        axes: dict[int, float] | None = None,
        pressed: list[str] | None = None,
        touch_xy: tuple[float, float] | None = None,
        abs_xy: tuple[float, float] | None = None,
        hold_strobe: bool = False,
        fine: bool = False,
        fast: bool = False,
        source_label: str = "Web Remote",
    ) -> None:
        """Accept live controller or multi-touch input from Chromium / Pi / tablet Web Remote."""
        if self._show is not None:
            slot = next((s for s in self._show.joystick_slots if str(s.get("id")) == slot_id), None)
            if slot is None or str(slot.get("device_id") or "").strip() != WEB_REMOTE_DEVICE_ID:
                return
        rt = self.runtime_for(slot_id)
        rt.web_last_ts = time.monotonic()
        rt.web_source_label = source_label
        if axes is not None:
            rt.web_axes = {int(k): max(-1.0, min(1.0, float(v))) for k, v in axes.items()}
        if pressed is not None:
            rt.web_pressed = {str(x) for x in pressed}
        rt.web_touch_xy = (
            (max(-1.0, min(1.0, float(touch_xy[0]))), max(-1.0, min(1.0, float(touch_xy[1]))))
            if touch_xy is not None
            else None
        )
        rt.web_abs_xy = (
            (max(0.0, min(1.0, float(abs_xy[0]))), max(0.0, min(1.0, float(abs_xy[1]))))
            if abs_xy is not None
            else None
        )
        rt.web_hold_strobe = bool(hold_strobe)
        rt.web_fine = bool(fine)
        rt.web_fast = bool(fast)

    def _read_pygame_device(self, index: int) -> tuple[dict[int, float], set[str]]:
        js = self._joysticks.get(index)
        axes: dict[int, float] = {}
        pressed: set[str] = set()
        if js is None:
            return axes, pressed
        try:
            if not js.get_init():
                return axes, pressed
            for a in range(js.get_numaxes()):
                axes[a] = float(js.get_axis(a))
            for b in range(js.get_numbuttons()):
                if js.get_button(b):
                    pressed.add(f"btn:{b}")
            for h in range(js.get_numhats()):
                hx, hy = js.get_hat(h)
                if hx != 0 or hy != 0:
                    pressed.add(f"hat:{h}:{hx},{hy}")
            # Treat analog trigger pull (> 0.5) as virtual button e.g. axis:5+
            for a, val in axes.items():
                if val > 0.55 and a >= 2:
                    pressed.add(f"axis:{a}+")
        except Exception:
            return axes, pressed
        return axes, pressed

    @property
    def overridden_slot_names(self) -> list[str]:
        """Return display names of slots currently holding manual Joystick Override."""
        if self._show is None:
            return []
        names: list[str] = []
        for s in self._show.joystick_slots or []:
            if not isinstance(s, dict) or not s.get("id"):
                continue
            sid = str(s["id"])
            if self.runtime_for(sid).manual_override:
                names.append(str(s.get("name") or sid))
        return names

    def _claimed_device_indices(self, target_slot: dict[str, Any]) -> set[int]:
        """Return device indices already claimed by other enabled slots.

        Explicitly pinned slots always claim their controller (allowing intentional sharing
        if two slots explicitly choose the same device). Auto/empty-device slots only take
        unclaimed controllers in slot order so separate spots never overlap by accident.
        """
        claimed: set[int] = set()
        if self._show is None or not self._devices:
            return claimed
        target_id = str(target_slot.get("id") or "")
        # Pass 1: explicit device_id assignments on other enabled slots
        for s in self._show.joystick_slots or []:
            if not isinstance(s, dict) or not s.get("enabled", True):
                continue
            sid = str(s.get("id") or "")
            if sid == target_id:
                continue
            pref = str(s.get("device_id") or "").strip()
            if not pref:
                continue
            for dev in self._devices:
                if dev.device_id == pref or dev.name == pref.split("#", 1)[0]:
                    claimed.add(dev.index)
                    break
        # Pass 2: earlier auto (empty device_id) enabled slots claim free controllers in order
        for s in self._show.joystick_slots or []:
            if not isinstance(s, dict) or not s.get("enabled", True):
                continue
            sid = str(s.get("id") or "")
            if sid == target_id:
                break
            if str(s.get("device_id") or "").strip():
                continue
            for dev in self._devices:
                if dev.index not in claimed:
                    claimed.add(dev.index)
                    break
        return claimed

    def _match_device_index(self, slot: dict[str, Any]) -> int | None:
        if not self._devices:
            return None
        pref = str(slot.get("device_id") or "").strip()
        if not pref or pref == WEB_REMOTE_DEVICE_ID:
            return None
        for dev in self._devices:
            if dev.device_id == pref:
                return dev.index
        base_name = pref.split("#", 1)[0]
        for dev in self._devices:
            if dev.name == base_name:
                return dev.index
        return None

    def _read_slot_inputs(
        self, slot: dict[str, Any], rt: JoystickSlotRuntime, now_mono: float
    ) -> tuple[dict[int, float], set[str]]:
        axes: dict[int, float] = {}
        pressed: set[str] = set()
        pref = str(slot.get("device_id") or "").strip()

        if pref == WEB_REMOTE_DEVICE_ID:
            web_fresh = (now_mono - rt.web_last_ts) <= self.WEB_WATCHDOG_S
            if web_fresh:
                if rt.web_axes:
                    axes.update(rt.web_axes)
                if rt.web_touch_xy is not None and (abs(rt.web_touch_xy[0]) > 1e-4 or abs(rt.web_touch_xy[1]) > 1e-4):
                    pan_axis = int(slot.get("pan_axis", 0) or 0)
                    tilt_axis = int(slot.get("tilt_axis", 1) or 1)
                    axes[pan_axis] = rt.web_touch_xy[0]
                    axes[tilt_axis] = rt.web_touch_xy[1]
                pressed |= rt.web_pressed
            if rt.web_custom_pressed:
                pressed |= rt.web_custom_pressed
            return axes, pressed

        if not pref:
            return axes, pressed

        idx = self._match_device_index(slot)
        if idx is not None:
            axes, pressed = self._read_pygame_device(idx)
        return axes, pressed

    @staticmethod
    def _shape_axis(raw: float, bias: float, deadzone: float, curve: float) -> float:
        val = max(-1.0, min(1.0, raw - bias))
        dz = max(0.01, min(0.45, float(deadzone)))
        mag = abs(val)
        if mag <= dz:
            return 0.0
        norm = (mag - dz) / max(1e-6, 1.0 - dz)
        curved = norm ** max(1.0, min(4.0, float(curve)))
        return curved if val >= 0.0 else -curved

    @staticmethod
    def _normalize_trigger_axis(rt: JoystickSlotRuntime, ax_idx: int, raw_val: float) -> float:
        """Normalize an analog trigger to [0.0, 1.0] for both [-1, 1] and [0, 1] drivers."""
        v = float(raw_val)
        prev_min = rt.axis_seen_min.get(ax_idx, v)
        if v < prev_min:
            prev_min = v
        rt.axis_seen_min[ax_idx] = prev_min
        norm = (v + 1.0) * 0.5 if prev_min < -0.1 else v
        return max(0.0, min(1.0, norm))

    def tick(self) -> None:
        """Called at ~40Hz from MainWindow timer to poll controllers and advance motion."""
        now_ns = time.monotonic_ns()
        dt_s = max(0.001, min(0.1, (now_ns - self._last_tick_ns) / 1_000_000_000.0))
        self._last_tick_ns = now_ns
        if self._sdl_ready and pygame is not None:
            try:
                pygame.event.pump()
                if pygame.joystick.get_count() != len(self._devices):
                    self.refresh_devices()
            except Exception:
                pass
        self._check_learn_capture()
        self.step(dt_s)

    def _check_learn_capture(self) -> None:
        if self._learn_callback is None:
            return
        for dev in self._devices:
            axes, pressed = self._read_pygame_device(dev.index)
            base_p = self._learn_baseline_pressed.get(dev.index, set())
            diff = pressed - base_p
            if diff:
                code = sorted(diff)[0]
                cb = self._learn_callback
                self._learn_callback = None
                itype = "hat" if code.startswith("hat:") else ("axis_btn" if code.startswith("axis:") else "button")
                cb(itype, code, self.friendly_input_label(code))
                return
            base_ax = self._learn_baseline_axes.get(dev.index, {})
            for ax_idx, val in sorted(axes.items()):
                if abs(val - float(base_ax.get(ax_idx, 0.0))) > 0.45:
                    code = f"axis:{ax_idx}"
                    cb = self._learn_callback
                    self._learn_callback = None
                    cb("axis", code, self.friendly_input_label(code))
                    return

    @staticmethod
    def friendly_input_label(code: str) -> str:
        labels = {
            "btn:0": "Btn 0 (A/Cross)",
            "btn:1": "Btn 1 (B/Circle)",
            "btn:2": "Btn 2 (X/Square)",
            "btn:3": "Btn 3 (Y/Triangle)",
            "btn:4": "Btn 4 (LB/Share)",
            "btn:5": "Btn 5 (RB)",
            "btn:6": "Btn 6 (Back/Options)",
            "btn:7": "Btn 7 (Start)",
            "hat:0:0,1": "D-Pad Up",
            "hat:0:0,-1": "D-Pad Down",
            "hat:0:1,0": "D-Pad Right",
            "hat:0,-1,0": "D-Pad Left",
            "axis:2": "Axis 2 (Right X)",
            "axis:3": "Axis 3 (Right Y)",
            "axis:4": "Axis 4 (LT / L2)",
            "axis:5": "Axis 5 (RT / R2)",
        }
        if code.startswith("web:"):
            return code.split(":", 1)[1].strip() or code
        return labels.get(code, code)

    def step(self, dt_s: float, now_mono: float | None = None) -> None:
        """Advance all followspot slots by dt_s seconds (deterministic & testable)."""
        if self._show is None:
            return
        now = time.monotonic() if now_mono is None else now_mono
        self._sync_slot_activation()

        for slot in self._show.joystick_slots or []:
            if not isinstance(slot, dict) or not slot.get("id"):
                continue
            sid = str(slot["id"])
            rt = self.runtime_for(sid)
            axes, pressed = self._read_slot_inputs(slot, rt, now)
            pending = set(rt.web_pending_presses)
            if pending:
                rt.web_pending_presses.clear()
                pressed |= pending
            just_pressed = (pressed - rt.prev_pressed) | pending
            just_released = rt.prev_pressed - pressed
            rt.prev_pressed = set(pressed)

            if not slot.get("enabled", True):
                continue

            # Mappings ALWAYS evaluate joystick_override even when cue-disarmed
            mappings = slot.get("mappings") or []
            for m in mappings:
                if not isinstance(m, dict):
                    continue
                if str(m.get("action", "")) == "joystick_override" and str(m.get("input_code", "")) in just_pressed:
                    self.set_manual_override(sid, not rt.manual_override)

            if not rt.active_control:
                rt.raw_pan = float(axes.get(int(slot.get("pan_axis", 0) or 0), 0.0))
                rt.raw_tilt = float(axes.get(int(slot.get("tilt_axis", 1) or 1), 0.0))
                rt.shaped_pan = 0.0
                rt.shaped_tilt = 0.0
                continue

            web_fresh = (now - rt.web_last_ts) <= self.WEB_WATCHDOG_S
            rt.fine_held = bool(web_fresh and rt.web_fine)
            rt.boost_held = bool(web_fresh and rt.web_fast)
            strobe_hold_pressed = bool(web_fresh and rt.web_hold_strobe)

            for m in mappings:
                if not isinstance(m, dict):
                    continue
                code = str(m.get("input_code", ""))
                action = str(m.get("action", ""))
                param = m.get("param", "")
                if not code or not action or action == "joystick_override":
                    continue
                if action == "param":
                    pkey = str(m.get("param_key") or "").strip()
                    pmode = str(m.get("mode") or "value").lower()
                    pval = max(0, min(255, int(m.get("value", 0) or 0)))
                    if not pkey:
                        continue
                    is_pure_axis = code.startswith("axis:") and not code.endswith("+")
                    if pmode == "slider" and is_pure_axis:
                        try:
                            ax_idx = int(code.split(":", 1)[1])
                        except ValueError:
                            ax_idx = -1
                        if ax_idx in axes:
                            raw_v = float(axes[ax_idx])
                            base_v = rt.axis_rest_baseline.setdefault(ax_idx, raw_v)
                            if abs(raw_v - base_v) > 0.04:
                                rt.axis_riding.add(code)
                            if code in rt.axis_riding:
                                norm_v = self._normalize_trigger_axis(rt, ax_idx, raw_v)
                                if norm_v <= 0.04:
                                    norm_v = 0.0
                                self._apply_param_value(slot, rt, pkey, int(round(norm_v * 255.0)))
                    elif pmode == "slider":
                        if code in just_pressed:
                            if pkey in rt.live_slider_params:
                                rt.live_slider_params.discard(pkey)
                                self._clear_param_value(rt, pkey)
                            else:
                                rt.live_slider_params.add(pkey)
                    else:
                        press_mode = str(m.get("press_mode") or "toggle").lower()
                        fade_ms = max(0, int(m.get("fade_ms", 0) or 0))
                        if code in just_pressed:
                            rt.live_slider_params.discard(pkey)
                            hkey = f"{code}|{pkey}"
                            fkey = self._param_fade_key(pkey)
                            if press_mode == "toggle":
                                if hkey in rt.toggle_prev_values:
                                    prev_state = rt.toggle_prev_values.pop(hkey, None)
                                    self._restore_param_state(slot, rt, pkey, prev_state, fade_ms, restoring_hkey=hkey)
                                else:
                                    inherited_state = None
                                    for tk in list(rt.toggle_prev_values.keys()):
                                        tk_pkey = tk.split("|", 1)[1] if "|" in tk else ""
                                        if self._param_fade_key(tk_pkey) == fkey:
                                            st = rt.toggle_prev_values.pop(tk, None)
                                            if inherited_state is None:
                                                inherited_state = st
                                    active_fade = rt.param_fades.get(fkey)
                                    if inherited_state is not None:
                                        rt.toggle_prev_values[hkey] = inherited_state
                                    elif isinstance(active_fade, dict) and active_fade.get("restoring_hkey") == hkey and active_fade.get("restoring_state") is not None:
                                        rt.toggle_prev_values[hkey] = active_fade["restoring_state"]
                                    else:
                                        rt.toggle_prev_values[hkey] = self._capture_param_state(slot, rt, pkey)
                                    self._start_or_apply_param_value(slot, rt, pkey, pval, fade_ms)
                            elif press_mode == "hold":
                                if hkey not in rt.hold_prev_values:
                                    active_fade = rt.param_fades.get(fkey)
                                    if isinstance(active_fade, dict) and active_fade.get("restoring_hkey") == hkey and active_fade.get("restoring_state") is not None:
                                        rt.hold_prev_values[hkey] = active_fade["restoring_state"]
                                    else:
                                        rt.hold_prev_values[hkey] = self._capture_param_state(slot, rt, pkey)
                                self._start_or_apply_param_value(slot, rt, pkey, pval, fade_ms)
                            else:
                                for tk in list(rt.toggle_prev_values.keys()):
                                    tk_pkey = tk.split("|", 1)[1] if "|" in tk else ""
                                    if self._param_fade_key(tk_pkey) == fkey:
                                        rt.toggle_prev_values.pop(tk, None)
                                self._start_or_apply_param_value(slot, rt, pkey, pval, fade_ms)
                        elif press_mode == "hold" and code in just_released:
                            hkey = f"{code}|{pkey}"
                            prev_state = rt.hold_prev_values.pop(hkey, None)
                            self._restore_param_state(slot, rt, pkey, prev_state, fade_ms, restoring_hkey=hkey)
                elif action == "fine_hold" and code in pressed:
                    rt.fine_held = True
                elif action == "boost_hold" and code in pressed:
                    rt.boost_held = True
                elif action == "hot_strobe":
                    hs_mode = str((slot.get("hot_strobe") or {}).get("mode", "hold"))
                    if hs_mode == "hold":
                        if code in pressed:
                            strobe_hold_pressed = True
                    elif code in just_pressed:
                        self._set_hot_strobe(slot, rt, not rt.hot_strobe_active)
                elif code in just_pressed:
                    self._execute_discrete_action(slot, rt, action, param)
                elif action in ("dimmer_bump", "channel_hold") and code in just_released:
                    if action == "dimmer_bump":
                        rt.dimmer_override = None
                        rt.trigger_dimmer_active = False
                    elif action == "channel_hold":
                        role = str(param).split(":", 1)[0]
                        rt.extra_overrides.pop(role, None)

            # Advance any active timed parameter fades (Trigger/Toggle/Hold fade-in & fade-out)
            with self._fade_lock:
                if rt.param_fades:
                    self._advance_param_fades(
                        slot,
                        rt,
                        dt_s,
                        now_ns=(time.monotonic_ns() if now_mono is None else None),
                    )

            # Live slider riding for any latched digital Slider-mode parameter mappings
            if rt.live_slider_params and self._on_parameter_lookup is not None:
                for pkey in list(rt.live_slider_params):
                    live_val = self._on_parameter_lookup(pkey)
                    if live_val is not None:
                        self._apply_param_value(slot, rt, pkey, max(0, min(255, int(live_val))))

            # Sync hold-mode hot strobe state cleanly
            hs_cfg = slot.get("hot_strobe") or {}
            if str(hs_cfg.get("mode", "hold")) == "hold":
                if strobe_hold_pressed != rt.hot_strobe_active:
                    self._set_hot_strobe(slot, rt, strobe_hold_pressed)

            # Continuous Zoom / Focus while mapped buttons are held
            for m in mappings:
                if not isinstance(m, dict):
                    continue
                code = str(m.get("input_code", ""))
                action = str(m.get("action", ""))
                if code in pressed and action in ("zoom_in", "zoom_out", "focus_in", "focus_out"):
                    self._step_continuous_optic(slot, rt, action, dt_s)

            # Trigger analog dimmer axis (leave cue dimmer intact at rest until pulled, then snap cleanly to 0 on fast release)
            trig_ax = slot.get("trigger_dimmer_axis")
            if trig_ax is not None and str(trig_ax) != "-1":
                raw_t = axes.get(int(trig_ax))
                if raw_t is not None:
                    norm_t = self._normalize_trigger_axis(rt, int(trig_ax), float(raw_t))
                    if bool(slot.get("trigger_dimmer_invert", False)):
                        norm_t = 1.0 - norm_t
                    if norm_t > 0.04:
                        rt.trigger_dimmer_active = True
                        rt.dimmer_override = max(0, min(255, int(round(norm_t * 255.0))))
                    elif rt.trigger_dimmer_active:
                        rt.dimmer_override = 0
                        rt.trigger_dimmer_active = False

            # Kinematics: pan & tilt with mandatory ease-in / ease-out
            pan_ax = int(slot["pan_axis"]) if slot.get("pan_axis") is not None else 0
            tilt_ax = int(slot["tilt_axis"]) if slot.get("tilt_axis") is not None else 1
            raw_x = float(axes.get(pan_ax, 0.0))
            raw_y = float(axes.get(tilt_ax, 0.0))
            if not math.isfinite(raw_x):
                raw_x = 0.0
            if not math.isfinite(raw_y):
                raw_y = 0.0
            rt.raw_pan = raw_x
            rt.raw_tilt = raw_y

            pan_min = max(0, min(65535, int(slot["pan_min"]) if slot.get("pan_min") is not None else 0))
            pan_max = max(pan_min, min(65535, int(slot["pan_max"]) if slot.get("pan_max") is not None else 65535))
            tilt_min = max(0, min(65535, int(slot["tilt_min"]) if slot.get("tilt_min") is not None else 0))
            tilt_max = max(tilt_min, min(65535, int(slot["tilt_max"]) if slot.get("tilt_max") is not None else 65535))

            smooth = max(0.15, min(0.95, float(slot.get("smoothness", 0.65))))
            # Exponential smoothing tau in [0.05s, 0.45s] guarantees smooth ease-in & ease-out
            tau = 0.04 + 0.42 * (smooth ** 1.4)
            alpha = 1.0 - math.exp(-dt_s / tau)

            if web_fresh and rt.web_abs_xy is not None:
                # Absolute Web touch stage pad: smooth ease toward target coordinate
                ax = rt.web_abs_xy[0]
                ay = rt.web_abs_xy[1]
                if bool(slot.get("invert_pan", False)):
                    ax = 1.0 - ax
                if bool(slot.get("invert_tilt", False)):
                    ay = 1.0 - ay
                tx = pan_min + ax * (pan_max - pan_min)
                ty = tilt_min + (1.0 - ay) * (tilt_max - tilt_min)
                rt.pan_f += (tx - rt.pan_f) * alpha
                rt.tilt_f += (ty - rt.tilt_f) * alpha
                rt.vel_pan = 0.0
                rt.vel_tilt = 0.0
            elif rt.parked:
                rt.vel_pan += (0.0 - rt.vel_pan) * alpha
                rt.vel_tilt += (0.0 - rt.vel_tilt) * alpha
                rt.shaped_pan = 0.0
                rt.shaped_tilt = 0.0
            elif str(slot.get("control_mode", "relative")) == "absolute":
                sx = self._shape_axis(
                    raw_x,
                    float(slot.get("pan_offset_bias", 0.0)),
                    float(slot.get("deadzone", 0.10)),
                    float(slot.get("response_curve", 2.2)),
                )
                sy = self._shape_axis(
                    raw_y,
                    float(slot.get("tilt_offset_bias", 0.0)),
                    float(slot.get("deadzone", 0.10)),
                    float(slot.get("response_curve", 2.2)),
                )
                if bool(slot.get("invert_pan", False)):
                    sx = -sx
                if bool(slot.get("invert_tilt", False)):
                    sy = -sy
                rt.shaped_pan = sx
                rt.shaped_tilt = sy
                tx = pan_min + ((sx + 1.0) * 0.5) * (pan_max - pan_min)
                ty = tilt_min + ((1.0 - sy) * 0.5) * (tilt_max - tilt_min)
                rt.pan_f += (tx - rt.pan_f) * alpha
                rt.tilt_f += (ty - rt.tilt_f) * alpha
                rt.vel_pan = 0.0
                rt.vel_tilt = 0.0
            else:
                sx = self._shape_axis(
                    raw_x,
                    float(slot.get("pan_offset_bias", 0.0)),
                    float(slot.get("deadzone", 0.10)),
                    float(slot.get("response_curve", 2.2)),
                )
                sy = self._shape_axis(
                    raw_y,
                    float(slot.get("tilt_offset_bias", 0.0)),
                    float(slot.get("deadzone", 0.10)),
                    float(slot.get("response_curve", 2.2)),
                )
                if bool(slot.get("invert_pan", False)):
                    sx = -sx
                if bool(slot.get("invert_tilt", False)):
                    sy = -sy
                rt.shaped_pan = sx
                rt.shaped_tilt = sy

                speed_pct = max(2.0, min(200.0, float(slot.get("travel_speed_pct", 35.0))))
                if rt.fine_held:
                    speed_pct *= max(0.05, float(slot.get("fine_multiplier", 0.25)))
                elif rt.boost_held:
                    speed_pct *= max(1.0, float(slot.get("boost_multiplier", 2.0)))

                max_vel = (speed_pct / 100.0) * 65535.0
                target_vx = sx * max_vel
                target_vy = -sy * max_vel  # stick up (-Y raw) tilts beam up
                rt.vel_pan += (target_vx - rt.vel_pan) * alpha
                rt.vel_tilt += (target_vy - rt.vel_tilt) * alpha
                if abs(target_vx) < 1e-3 and abs(rt.vel_pan) < 4.0:
                    rt.vel_pan = 0.0
                if abs(target_vy) < 1e-3 and abs(rt.vel_tilt) < 4.0:
                    rt.vel_tilt = 0.0
                rt.pan_f = max(float(pan_min), min(float(pan_max), rt.pan_f + rt.vel_pan * dt_s))
                rt.tilt_f = max(float(tilt_min), min(float(tilt_max), rt.tilt_f + rt.vel_tilt * dt_s))

            self._push_slot_to_artnet(slot, rt)

    def _set_hot_strobe(self, slot: dict[str, Any], rt: JoystickSlotRuntime, active: bool) -> None:
        cfg = slot.get("hot_strobe") or {}
        role = str(cfg.get("channel_role") or "strobe")
        channels = self.resolve_slot_channels(slot)
        if active and not rt.hot_strobe_active:
            rt.hot_strobe_active = True
            rt.hot_strobe_prev_dimmer = rt.dimmer_override
            rt.hot_strobe_prev_rgbwauv = (
                list(rt.color_active_override.get("rgbwauv", []))
                if isinstance(rt.color_active_override, dict) and "rgbwauv" in rt.color_active_override
                else None
            )
            rt.extra_overrides[role] = max(0, min(255, int(cfg.get("strobe_value", 210))))
            if bool(cfg.get("use_dimmer", True)):
                rt.dimmer_override = max(0, min(255, int(cfg.get("dimmer_value", 255))))
            if bool(cfg.get("use_color", False)):
                fc = [max(0, min(255, int(x))) for x in (cfg.get("flash_color") or [255, 255, 255, 255, 0, 0])]
                while len(fc) < 6:
                    fc.append(0)
                rt.color_active_override = {"rgbwauv": fc[:6], "_hot_flash": True}
        elif not active and rt.hot_strobe_active:
            rt.hot_strobe_active = False
            open_val = int(cfg.get("open_value", 0))
            if open_val == 0:
                rt.extra_overrides.pop(role, None)
            else:
                rt.extra_overrides[role] = open_val
            rt.dimmer_override = rt.hot_strobe_prev_dimmer
            rt.hot_strobe_prev_dimmer = None
            if isinstance(rt.color_active_override, dict) and rt.color_active_override.get("_hot_flash"):
                if rt.hot_strobe_prev_rgbwauv is not None:
                    rt.color_active_override = {"rgbwauv": rt.hot_strobe_prev_rgbwauv}
                else:
                    rt.color_active_override = None
            rt.hot_strobe_prev_rgbwauv = None
            # Re-push immediately if channels exist
            if channels and self._artnet is not None:
                self._push_slot_to_artnet(slot, rt)

    def _step_continuous_optic(
        self, slot: dict[str, Any], rt: JoystickSlotRuntime, action: str, dt_s: float
    ) -> None:
        channels = self.resolve_slot_channels(slot)
        if not channels:
            return
        ch0 = channels[0]
        if action in ("zoom_in", "zoom_out"):
            if rt.zoom_val is None and self._artnet is not None:
                rt.zoom_val = float(self._artnet.get_fixture_current_role_value(ch0, "zoom", 128))
            cur = 128.0 if rt.zoom_val is None else rt.zoom_val
            delta = (110.0 * dt_s) * (1.0 if action == "zoom_in" else -1.0)
            rt.zoom_val = max(0.0, min(255.0, cur + delta))
            rt.extra_overrides["zoom"] = int(round(rt.zoom_val))
        else:
            if rt.focus_val is None and self._artnet is not None:
                rt.focus_val = float(self._artnet.get_fixture_current_role_value(ch0, "focus", 128))
            cur = 128.0 if rt.focus_val is None else rt.focus_val
            delta = (110.0 * dt_s) * (1.0 if action == "focus_in" else -1.0)
            rt.focus_val = max(0.0, min(255.0, cur + delta))
            rt.extra_overrides["focus"] = int(round(rt.focus_val))

    def _apply_color_step(self, slot: dict[str, Any], rt: JoystickSlotRuntime, idx: int) -> None:
        steps = slot.get("color_steps") or []
        if not steps:
            return
        idx = idx % len(steps)
        rt.color_step_idx = idx
        step = steps[idx]
        mode = str(step.get("mode", "rgbwauv"))
        if mode == "channel":
            role = str(step.get("channel_role") or "color_macro")
            rt.extra_overrides[role] = max(0, min(255, int(step.get("value", 0))))
            rt.color_active_override = None
        else:
            rgb = [max(0, min(255, int(x))) for x in (step.get("rgbwauv") or [255, 255, 255, 0, 0, 0])]
            while len(rgb) < 6:
                rgb.append(0)
            rt.color_active_override = {"rgbwauv": rgb[:6]}

    def _apply_gobo_step(self, slot: dict[str, Any], rt: JoystickSlotRuntime, idx: int) -> None:
        steps = slot.get("gobo_steps") or []
        if not steps:
            return
        idx = idx % len(steps)
        rt.gobo_step_idx = idx
        step = steps[idx]
        role = str(step.get("channel_role") or "gobo")
        val = max(0, min(255, int(step.get("value", 0))))
        if val == 0 and role in rt.extra_overrides:
            # Allow step 0 ("Open") to output 0 explicitly when selected
            rt.extra_overrides[role] = 0
        else:
            rt.extra_overrides[role] = val

    def trigger_slot_action(self, slot_id: str, action: str, param: Any = "") -> None:
        """Public trigger hook used by Web Remote buttons & UI test triggers."""
        if self._show is None:
            return
        slot = next((s for s in self._show.joystick_slots if str(s.get("id")) == slot_id), None)
        if slot is None:
            return
        rt = self.runtime_for(slot_id)
        if action == "web_btn_down":
            code = str(param or "").strip()
            if code and str(slot.get("device_id") or "").strip() == WEB_REMOTE_DEVICE_ID:
                rt.web_custom_pressed.add(code)
                rt.web_pending_presses.add(code)
            return
        if action == "web_btn_up":
            code = str(param or "").strip()
            if code:
                rt.web_custom_pressed.discard(code)
            return
        if action == "toggle_invert_pan":
            slot["invert_pan"] = (
                (not bool(slot.get("invert_pan", False)))
                if param in ("", None)
                else bool(param)
            )
            if self._on_status_changed is not None:
                self._on_status_changed()
            return
        if action == "toggle_invert_tilt":
            slot["invert_tilt"] = (
                (not bool(slot.get("invert_tilt", False)))
                if param in ("", None)
                else bool(param)
            )
            if self._on_status_changed is not None:
                self._on_status_changed()
            return
        if action == "joystick_override":
            self.set_manual_override(slot_id, not rt.manual_override)
            return
        if not rt.active_control:
            return
        self._execute_discrete_action(slot, rt, action, param)
        self._push_slot_to_artnet(slot, rt)

    def _execute_discrete_action(
        self, slot: dict[str, Any], rt: JoystickSlotRuntime, action: str, param: Any
    ) -> None:
        if action == "park_toggle":
            rt.parked = not rt.parked
        elif action == "home":
            pan_h = 32768
            tilt_h = 16384
            if self._artnet is not None:
                if self._artnet._home_pan_16bit is not None:
                    pan_h = int(self._artnet._home_pan_16bit)
                if self._artnet._home_tilt_16bit is not None:
                    tilt_h = int(self._artnet._home_tilt_16bit)
            rt.pan_f = float(pan_h)
            rt.tilt_f = float(tilt_h)
            rt.vel_pan = 0.0
            rt.vel_tilt = 0.0
        elif action == "dimmer_toggle":
            if rt.dimmer_override is None or rt.dimmer_override == 0:
                rt.dimmer_override = 255
            else:
                rt.dimmer_override = None
                rt.trigger_dimmer_active = False
        elif action == "dimmer_bump":
            rt.dimmer_override = 255
        elif action == "dimmer_set":
            if param in (None, ""):
                rt.dimmer_override = None
                rt.trigger_dimmer_active = False
            else:
                rt.dimmer_override = max(0, min(255, int(param)))
        elif action == "color_next":
            self._apply_color_step(slot, rt, rt.color_step_idx + 1)
        elif action == "color_prev":
            self._apply_color_step(slot, rt, rt.color_step_idx - 1)
        elif action == "color_set":
            try:
                self._apply_color_step(slot, rt, int(param))
            except (TypeError, ValueError):
                pass
        elif action == "color_clear":
            rt.color_active_override = None
        elif action == "gobo_next":
            self._apply_gobo_step(slot, rt, rt.gobo_step_idx + 1)
        elif action == "gobo_prev":
            self._apply_gobo_step(slot, rt, rt.gobo_step_idx - 1)
        elif action == "gobo_set":
            try:
                self._apply_gobo_step(slot, rt, int(param))
            except (TypeError, ValueError):
                pass
        elif action == "channel_set":
            # param formats: "role:val" or {"channel_role": role, "value": v}
            if isinstance(param, dict):
                role = str(param.get("channel_role") or "raw")
                val = max(0, min(255, int(param.get("value", 0))))
                if rt.extra_overrides.get(role) == val and bool(param.get("toggle", True)):
                    rt.extra_overrides.pop(role, None)
                else:
                    rt.extra_overrides[role] = val
            else:
                txt = str(param or "")
                if ":" in txt:
                    role, val_s = txt.split(":", 1)
                    try:
                        val = max(0, min(255, int(val_s)))
                        if role.isdigit():
                            rt.raw_channel_overrides[role] = val
                        else:
                            rt.extra_overrides[role] = val
                    except ValueError:
                        pass
        elif action == "zoom_step":
            self._step_continuous_optic(slot, rt, "zoom_in" if int(param or 0) >= 0 else "zoom_out", 0.08)
        elif action == "cue_go" and self._on_cue_go is not None:
            self._on_cue_go()
        elif action == "cue_stop" and self._on_cue_stop is not None:
            self._on_cue_stop()

    _COLOR_KEYS = ("red", "green", "blue", "white", "amber", "uv")

    def _param_fade_key(self, param_key: str) -> str:
        if param_key == "dimmer":
            return "dimmer"
        if param_key.startswith("color:"):
            return "color:rgbwauv"
        if param_key.startswith("role:"):
            parts = param_key.split(":")
            role = parts[1] if len(parts) > 1 else "raw"
            off = parts[2] if len(parts) > 2 else ""
            return f"role:{role}:{off}"
        return param_key

    def _current_rgbwauv_list(self, slot: dict[str, Any], rt: JoystickSlotRuntime) -> list[int]:
        if isinstance(rt.color_active_override, dict) and "rgbwauv" in rt.color_active_override:
            cur = [max(0, min(255, int(x))) for x in rt.color_active_override["rgbwauv"]]
            while len(cur) < 6:
                cur.append(0)
            return cur[:6]
        channels = self.resolve_slot_channels(slot)
        if channels and self._artnet is not None:
            ch0 = channels[0]
            return [
                int(self._artnet.get_fixture_current_role_value(ch0, role, 0))
                for role in self._COLOR_KEYS
            ]
        return [0, 0, 0, 0, 0, 0]

    def _capture_param_state(
        self, slot: dict[str, Any], rt: JoystickSlotRuntime, param_key: str
    ) -> dict[str, Any]:
        channels = self.resolve_slot_channels(slot)
        ch0 = channels[0] if channels else None
        if param_key == "dimmer":
            live_v = int(self._artnet.get_fixture_current_role_value(ch0, "dimmer", 0)) if (ch0 is not None and self._artnet is not None) else 0
            return {"kind": "dimmer", "override": rt.dimmer_override, "live": live_v}
        if param_key.startswith("color:"):
            ov = (
                list(rt.color_active_override.get("rgbwauv", [0, 0, 0, 0, 0, 0]))
                if isinstance(rt.color_active_override, dict) and "rgbwauv" in rt.color_active_override
                else None
            )
            return {"kind": "color", "override": ov, "live": self._current_rgbwauv_list(slot, rt)}
        if param_key.startswith("role:"):
            parts = param_key.split(":")
            role = parts[1] if len(parts) > 1 else "raw"
            off = parts[2] if len(parts) > 2 else ""
            ov_r = rt.extra_overrides.get(role) if role and role != "raw" else None
            ov_raw = rt.raw_channel_overrides.get(str(off)) if off else None
            live_v = int(self._artnet.get_fixture_current_role_value(ch0, role, 0)) if (ch0 is not None and self._artnet is not None and role and role != "raw") else 0
            return {"kind": "role", "role": role, "off": str(off), "override": ov_r, "raw_override": ov_raw, "live": live_v}
        return {"kind": "none", "override": None, "live": 0}

    def _start_or_apply_param_value(
        self, slot: dict[str, Any], rt: JoystickSlotRuntime, param_key: str, val: int, fade_ms: int
    ) -> None:
        with self._fade_lock:
            self._start_or_apply_param_value_locked(slot, rt, param_key, val, fade_ms)

    def _start_or_apply_param_value_locked(
        self, slot: dict[str, Any], rt: JoystickSlotRuntime, param_key: str, val: int, fade_ms: int
    ) -> None:
        fkey = self._param_fade_key(param_key)
        if fade_ms <= 0:
            rt.param_fades.pop(fkey, None)
            self._apply_param_value(slot, rt, param_key, val)
            return
        dur_s = float(fade_ms) / 1000.0
        now_ns = time.monotonic_ns()
        dur_ns = max(1, int(fade_ms) * 1_000_000)
        channels = self.resolve_slot_channels(slot)
        ch0 = channels[0] if channels else None
        if param_key == "dimmer":
            start_v = int(rt.dimmer_override) if rt.dimmer_override is not None else (
                int(self._artnet.get_fixture_current_role_value(ch0, "dimmer", 0))
                if (ch0 is not None and self._artnet is not None) else 0
            )
            rt.param_fades[fkey] = {
                "kind": "dimmer", "param_key": param_key,
                "start": float(start_v), "target": float(max(0, min(255, int(val)))),
                "elapsed": 0.0, "duration": dur_s,
                "start_ns": now_ns, "duration_ns": dur_ns,
                "clear_on_done": False,
            }
        elif param_key.startswith("color:rgb:"):
            parts = param_key.split(":", 2)[2].split(",")
            if len(parts) >= 3:
                try:
                    r, g, b = (max(0, min(255, int(p.strip()))) for p in parts[:3])
                    start_rgb = self._current_rgbwauv_list(slot, rt)
                    rt.param_fades[fkey] = {
                        "kind": "color", "param_key": param_key,
                        "start": [float(x) for x in start_rgb],
                        "target": [float(r), float(g), float(b), 0.0, 0.0, 0.0],
                        "elapsed": 0.0, "duration": dur_s,
                        "start_ns": now_ns, "duration_ns": dur_ns,
                        "clear_on_done": False,
                    }
                except ValueError:
                    pass
        elif param_key.startswith("color:"):
            cname = param_key.split(":", 1)[1].lower()
            if cname in self._COLOR_KEYS:
                idx = self._COLOR_KEYS.index(cname)
                start_rgb = self._current_rgbwauv_list(slot, rt)
                tgt_rgb = list(start_rgb)
                tgt_rgb[idx] = max(0, min(255, int(val)))
                rt.param_fades[fkey] = {
                    "kind": "color", "param_key": param_key,
                    "start": [float(x) for x in start_rgb],
                    "target": [float(x) for x in tgt_rgb],
                    "elapsed": 0.0, "duration": dur_s,
                    "start_ns": now_ns, "duration_ns": dur_ns,
                    "clear_on_done": False,
                }
        elif param_key.startswith("role:"):
            parts = param_key.split(":")
            role = parts[1] if len(parts) > 1 else "raw"
            off = parts[2] if len(parts) > 2 else ""
            if role and role != "raw" and role in rt.extra_overrides:
                start_v = int(rt.extra_overrides[role])
            elif off and str(off) in rt.raw_channel_overrides:
                start_v = int(rt.raw_channel_overrides[str(off)])
            elif ch0 is not None and self._artnet is not None and role and role != "raw":
                start_v = int(self._artnet.get_fixture_current_role_value(ch0, role, 0))
            else:
                start_v = 0
            rt.param_fades[fkey] = {
                "kind": "role", "param_key": param_key, "role": role, "off": str(off),
                "start": float(start_v), "target": float(max(0, min(255, int(val)))),
                "elapsed": 0.0, "duration": dur_s,
                "start_ns": now_ns, "duration_ns": dur_ns,
                "clear_on_done": False,
            }

    def _restore_param_state(
        self,
        slot: dict[str, Any],
        rt: JoystickSlotRuntime,
        param_key: str,
        prev_state: dict[str, Any] | None,
        fade_ms: int,
        restoring_hkey: str = "",
    ) -> None:
        with self._fade_lock:
            self._restore_param_state_locked(slot, rt, param_key, prev_state, fade_ms, restoring_hkey)

    def _restore_param_state_locked(
        self,
        slot: dict[str, Any],
        rt: JoystickSlotRuntime,
        param_key: str,
        prev_state: dict[str, Any] | None,
        fade_ms: int,
        restoring_hkey: str = "",
    ) -> None:
        fkey = self._param_fade_key(param_key)
        if not prev_state or prev_state.get("kind") == "none":
            rt.param_fades.pop(fkey, None)
            self._clear_param_value(rt, param_key)
            return
        kind = prev_state.get("kind")
        had_override = prev_state.get("override") is not None or prev_state.get("raw_override") is not None
        if fade_ms <= 0:
            rt.param_fades.pop(fkey, None)
            if kind == "dimmer":
                rt.dimmer_override = prev_state.get("override")
            elif kind == "color":
                ov = prev_state.get("override")
                rt.color_active_override = {"rgbwauv": list(ov)} if ov is not None else None
            elif kind == "role":
                role = str(prev_state.get("role") or "")
                off = str(prev_state.get("off") or "")
                if role and role != "raw":
                    if prev_state.get("override") is not None:
                        rt.extra_overrides[role] = int(prev_state["override"])
                    else:
                        rt.extra_overrides.pop(role, None)
                if off:
                    if prev_state.get("raw_override") is not None:
                        rt.raw_channel_overrides[off] = int(prev_state["raw_override"])
                    else:
                        rt.raw_channel_overrides.pop(off, None)
            return

        dur_s = float(fade_ms) / 1000.0
        now_ns = time.monotonic_ns()
        dur_ns = max(1, int(fade_ms) * 1_000_000)
        channels = self.resolve_slot_channels(slot)
        ch0 = channels[0] if channels else None
        if kind == "dimmer":
            cur_v = int(rt.dimmer_override) if rt.dimmer_override is not None else int(prev_state.get("live", 0))
            tgt_v = int(prev_state["override"]) if had_override else int(prev_state.get("live", 0))
            rt.param_fades[fkey] = {
                "kind": "dimmer", "param_key": param_key,
                "start": float(cur_v), "target": float(tgt_v),
                "elapsed": 0.0, "duration": dur_s,
                "start_ns": now_ns, "duration_ns": dur_ns,
                "clear_on_done": not had_override,
                "restoring_hkey": restoring_hkey, "restoring_state": prev_state,
            }
        elif kind == "color":
            cur_rgb = self._current_rgbwauv_list(slot, rt)
            tgt_rgb = list(prev_state["override"]) if had_override else list(prev_state.get("live", [0, 0, 0, 0, 0, 0]))
            while len(tgt_rgb) < 6:
                tgt_rgb.append(0)
            rt.param_fades[fkey] = {
                "kind": "color", "param_key": param_key,
                "start": [float(x) for x in cur_rgb],
                "target": [float(x) for x in tgt_rgb[:6]],
                "elapsed": 0.0, "duration": dur_s,
                "start_ns": now_ns, "duration_ns": dur_ns,
                "clear_on_done": not had_override,
                "restoring_hkey": restoring_hkey, "restoring_state": prev_state,
            }
        elif kind == "role":
            role = str(prev_state.get("role") or "")
            off = str(prev_state.get("off") or "")
            if role and role != "raw" and role in rt.extra_overrides:
                cur_v = int(rt.extra_overrides[role])
            elif off and off in rt.raw_channel_overrides:
                cur_v = int(rt.raw_channel_overrides[off])
            elif ch0 is not None and self._artnet is not None and role and role != "raw":
                cur_v = int(self._artnet.get_fixture_current_role_value(ch0, role, 0))
            else:
                cur_v = int(prev_state.get("live", 0))
            tgt_v = int(prev_state["override"] if prev_state.get("override") is not None else (prev_state["raw_override"] if prev_state.get("raw_override") is not None else prev_state.get("live", 0)))
            rt.param_fades[fkey] = {
                "kind": "role", "param_key": param_key, "role": role, "off": off,
                "start": float(cur_v), "target": float(tgt_v),
                "elapsed": 0.0, "duration": dur_s,
                "start_ns": now_ns, "duration_ns": dur_ns,
                "clear_on_done": not had_override,
                "restoring_hkey": restoring_hkey, "restoring_state": prev_state,
            }

    def advance_fades_at(self, now_ns: int) -> None:
        """Advance active parameter fades on the locked 40Hz Art-Net clock."""
        if self._show is None:
            return
        with self._fade_lock:
            for slot in self._show.joystick_slots or []:
                if not isinstance(slot, dict) or not slot.get("id"):
                    continue
                rt = self._runtimes.get(str(slot["id"]))
                if rt is not None and rt.active_control and rt.param_fades:
                    self._advance_param_fades(slot, rt, 0.0, now_ns=now_ns)
                    self._push_slot_to_artnet(slot, rt)

    def _advance_param_fades(
        self,
        slot: dict[str, Any],
        rt: JoystickSlotRuntime,
        dt_s: float,
        now_ns: int | None = None,
    ) -> None:
        finished: list[str] = []
        for fkey, fade in list(rt.param_fades.items()):
            if now_ns is not None and "start_ns" in fade:
                dur_ns = max(1, int(fade.get("duration_ns", 1)))
                t = max(0.0, min(1.0, (now_ns - int(fade["start_ns"])) / float(dur_ns)))
            else:
                fade["elapsed"] = float(fade.get("elapsed", 0.0)) + dt_s
                dur = max(1e-4, float(fade.get("duration", 0.0)))
                t = max(0.0, min(1.0, fade["elapsed"] / dur))
            kind = fade.get("kind")
            if kind == "dimmer":
                s_v = float(fade["start"])
                e_v = float(fade["target"])
                rt.dimmer_override = max(0, min(255, int(round(s_v + (e_v - s_v) * t))))
            elif kind == "color":
                s_c = fade["start"]
                e_c = fade["target"]
                blended = [
                    max(0, min(255, int(round(s_c[i] + (e_c[i] - s_c[i]) * t))))
                    for i in range(6)
                ]
                rt.color_active_override = {"rgbwauv": blended}
            elif kind == "role":
                s_v = float(fade["start"])
                e_v = float(fade["target"])
                val_i = max(0, min(255, int(round(s_v + (e_v - s_v) * t))))
                role = str(fade.get("role") or "")
                off = str(fade.get("off") or "")
                if role and role != "raw":
                    rt.extra_overrides[role] = val_i
                if off:
                    rt.raw_channel_overrides[off] = val_i
            if t >= 1.0:
                if fade.get("clear_on_done"):
                    self._clear_param_value(rt, str(fade.get("param_key", "")))
                finished.append(fkey)
        for fkey in finished:
            rt.param_fades.pop(fkey, None)

    def _apply_param_value(
        self, slot: dict[str, Any], rt: JoystickSlotRuntime, param_key: str, val: int
    ) -> None:
        v = max(0, min(255, int(val)))
        if param_key == "dimmer":
            rt.dimmer_override = v
            return
        if param_key.startswith("color:rgb:"):
            parts = param_key.split(":", 2)[2].split(",")
            if len(parts) >= 3:
                try:
                    r, g, b = (max(0, min(255, int(p.strip()))) for p in parts[:3])
                    rt.color_active_override = {"rgbwauv": [r, g, b, 0, 0, 0]}
                except ValueError:
                    pass
            return
        if param_key.startswith("color:"):
            cname = param_key.split(":", 1)[1].lower()
            if cname in self._COLOR_KEYS:
                idx = self._COLOR_KEYS.index(cname)
                cur = (
                    list(rt.color_active_override.get("rgbwauv", [0, 0, 0, 0, 0, 0]))
                    if isinstance(rt.color_active_override, dict)
                    else [0, 0, 0, 0, 0, 0]
                )
                while len(cur) < 6:
                    cur.append(0)
                cur[idx] = v
                rt.color_active_override = {"rgbwauv": cur[:6]}
            return
        if param_key.startswith("role:"):
            parts = param_key.split(":")
            role = parts[1] if len(parts) > 1 else "raw"
            off = parts[2] if len(parts) > 2 else ""
            if role and role != "raw":
                rt.extra_overrides[role] = v
            if off:
                rt.raw_channel_overrides[str(off)] = v

    def _clear_param_value(self, rt: JoystickSlotRuntime, param_key: str) -> None:
        if param_key == "dimmer":
            rt.dimmer_override = None
        elif param_key.startswith("color:"):
            rt.color_active_override = None
        elif param_key.startswith("role:"):
            parts = param_key.split(":")
            role = parts[1] if len(parts) > 1 else ""
            off = parts[2] if len(parts) > 2 else ""
            if role and role != "raw":
                rt.extra_overrides.pop(role, None)
            if off:
                rt.raw_channel_overrides.pop(str(off), None)

    def _push_slot_to_artnet(self, slot: dict[str, Any], rt: JoystickSlotRuntime) -> None:
        if self._artnet is None or not rt.active_control:
            return
        state: dict[str, Any] = {
            "pan_16bit": max(0, min(65535, int(round(rt.pan_f)))),
            "tilt_16bit": max(0, min(65535, int(round(rt.tilt_f)))),
        }
        if rt.dimmer_override is not None:
            state["dimmer_force"] = rt.dimmer_override
            state["dimmer"] = rt.dimmer_override
        if isinstance(rt.color_active_override, dict) and "rgbwauv" in rt.color_active_override:
            state["rgbwauv"] = list(rt.color_active_override["rgbwauv"])
        if rt.extra_overrides:
            state["extra_channels"] = dict(rt.extra_overrides)
        if rt.raw_channel_overrides:
            state["raw_channels"] = dict(rt.raw_channel_overrides)

        for ch_num in self.resolve_slot_channels(slot):
            self._artnet.set_followspot_override(ch_num, state)

    _WEB_UTILITY_LABELS: dict[str, str] = {
        "joystick_override": "Override",
        "hot_strobe": "Strobe",
        "fine_hold": "Fine",
        "boost_hold": "Boost",
        "park_toggle": "Park",
        "home": "Home",
        "color_next": "Color +",
        "color_prev": "Color -",
        "gobo_next": "Gobo +",
        "gobo_prev": "Gobo -",
        "zoom_in": "Zoom +",
        "zoom_out": "Zoom -",
        "focus_in": "Focus +",
        "focus_out": "Focus -",
        "cue_go": "GO",
        "cue_stop": "Stop",
    }

    def _is_custom_btn_active(
        self, rt: JoystickSlotRuntime, code: str, m: dict[str, Any]
    ) -> bool:
        if code in rt.web_custom_pressed:
            return True
        action = str(m.get("action") or "").strip()
        if action == "joystick_override":
            return bool(rt.manual_override)
        if action == "hot_strobe":
            return bool(rt.hot_strobe_active)
        if action == "park_toggle":
            return bool(rt.parked)
        if action == "fine_hold":
            return bool(rt.fine_held)
        if action == "boost_hold":
            return bool(rt.boost_held)
        if action == "param":
            pkey = str(m.get("param_key") or "").strip()
            pmode = str(m.get("mode") or "value").lower()
            if not pkey:
                return False
            if pmode == "slider":
                return pkey in rt.live_slider_params
            if str(m.get("press_mode") or "toggle").lower() == "toggle":
                return f"{code}|{pkey}" in rt.toggle_prev_values
            try:
                pval = max(0, min(255, int(m.get("value", 0) or 0)))
            except (TypeError, ValueError):
                return False
            if pkey == "dimmer":
                return rt.dimmer_override == pval
            if pkey.startswith("color:rgb:") and isinstance(rt.color_active_override, dict):
                parts = pkey.split(":", 2)[2].split(",")
                cur_rgb = rt.color_active_override.get("rgbwauv") or []
                if len(parts) >= 3 and len(cur_rgb) >= 3:
                    try:
                        tgt = [max(0, min(255, int(p.strip()))) for p in parts[:3]]
                        return [int(cur_rgb[i]) for i in range(3)] == tgt
                    except ValueError:
                        return False
            if pkey.startswith("role:"):
                parts = pkey.split(":")
                role = parts[1] if len(parts) > 1 else ""
                off = parts[2] if len(parts) > 2 else ""
                if role and role != "raw" and role in rt.extra_overrides:
                    return rt.extra_overrides.get(role) == pval
                if off and str(off) in rt.raw_channel_overrides:
                    return rt.raw_channel_overrides.get(str(off)) == pval
        return False

    def _build_web_custom_buttons(
        self, slot: dict[str, Any], rt: JoystickSlotRuntime
    ) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for m in slot.get("mappings") or []:
            if not isinstance(m, dict):
                continue
            code = str(m.get("input_code") or "").strip()
            if not code.startswith("web:"):
                continue
            num_str = code.split(":", 1)[1].strip() or str(len(out) + 1)
            action = str(m.get("action") or "").strip()
            assigned = bool(action and action != "none")
            if action == "param":
                lbl = str(m.get("param_label") or m.get("param_key") or num_str).strip()
            elif action in self._WEB_UTILITY_LABELS:
                lbl = self._WEB_UTILITY_LABELS[action]
            elif assigned:
                lbl = action.replace("_", " ").title()
            else:
                lbl = num_str
            out.append(
                {
                    "code": code,
                    "num": num_str,
                    "label": lbl,
                    "color": str(m.get("color") or "").strip(),
                    "press_mode": str(m.get("press_mode") or "toggle").lower(),
                    "assigned": assigned,
                    "active": self._is_custom_btn_active(rt, code, m),
                }
            )
        return out

    def build_web_state(self) -> dict[str, Any]:
        """Serialize joystick slots and live runtime status for Web Remote."""
        slots_out: list[dict[str, Any]] = []
        if self._show is not None:
            for s in self._show.joystick_slots or []:
                if not isinstance(s, dict) or not s.get("id"):
                    continue
                sid = str(s["id"])
                rt = self.runtime_for(sid)
                csteps = s.get("color_steps") or []
                gsteps = s.get("gobo_steps") or []
                cur_c = csteps[rt.color_step_idx % len(csteps)] if csteps else None
                cur_g = gsteps[rt.gobo_step_idx % len(gsteps)] if gsteps else None
                slots_out.append(
                    {
                        "id": sid,
                        "name": str(s.get("name") or sid),
                        "enabled": bool(s.get("enabled", True)),
                        "device_id": str(s.get("device_id") or ""),
                        "is_web_remote": str(s.get("device_id") or "").strip() == WEB_REMOTE_DEVICE_ID,
                        "active": bool(rt.active_control),
                        "manual_override": bool(rt.manual_override),
                        "parked": bool(rt.parked),
                        "hot_strobe": bool(rt.hot_strobe_active),
                        "invert_pan": bool(s.get("invert_pan", False)),
                        "invert_tilt": bool(s.get("invert_tilt", False)),
                        "dimmer": rt.dimmer_override,
                        "pan_16bit": int(round(rt.pan_f)),
                        "tilt_16bit": int(round(rt.tilt_f)),
                        "color_idx": rt.color_step_idx,
                        "color_label": str(cur_c.get("label", "")) if isinstance(cur_c, dict) else "",
                        "color_steps": copy.deepcopy(csteps),
                        "gobo_idx": rt.gobo_step_idx,
                        "gobo_label": str(cur_g.get("label", "")) if isinstance(cur_g, dict) else "",
                        "gobo_steps": copy.deepcopy(gsteps),
                        "fading": bool(rt.param_fades),
                        "custom_buttons": self._build_web_custom_buttons(s, rt),
                    }
                )
        return {
            "cue_armed": bool(self._cue_armed),
            "manual_override": bool(self.has_manual_override),
            "any_active": bool(self.any_active),
            "has_active_fades": any(bool(rt.param_fades) for rt in self._runtimes.values()),
            "slots": slots_out,
        }
