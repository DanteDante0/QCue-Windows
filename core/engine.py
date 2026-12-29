"""Deterministic CueEngine state machine coordinating ArtNet, Audio, Video, Fade, and Devamp."""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
import threading
import time
from typing import Any, Callable

from core.artnet import ArtNetEngine
from core.show_model import (
    AudioCue,
    BaseCue,
    ChaseCue,
    CueState,
    DevampCue,
    FadeCue,
    FadeCurve,
    FollowMode,
    GroupCue,
    GroupMode,
    ImageCue,
    LightCue,
    OscCue,
    Show,
    TextCue,
    VideoCue,
    effective_cue_duration_ms,
    normalize_group_mode,
)


DEFAULT_PRELOAD_CAP = 12
DOUBLE_PANIC_WINDOW_NS = 500_000_000  # 500 ms


@dataclass
class CueRuntime:
    """Live runtime tracking for a single cue."""

    cue_id: str
    state: CueState = CueState.UNLOADED
    started_ns: int = 0
    phase_start_ns: int = 0
    paused_elapsed_ns: int = 0
    audition: bool = False
    follow_fired: bool = False
    fade_out_started: bool = False
    error_message: str | None = None
    active_group_id: str | None = None
    joystick_off_seq: int = 0

    def elapsed_ms(self, now_ns: int) -> int:
        if self.state == CueState.PAUSED:
            return int(self.paused_elapsed_ns // 1_000_000)
        if self.state in (CueState.PRE_WAIT, CueState.RUNNING, CueState.POST_WAIT):
            return max(0, int((now_ns - self.phase_start_ns) // 1_000_000))
        return 0


class CueEngine:
    """Thread-safe cue sequencer driven by a single time.monotonic_ns() clock."""

    def __init__(
        self,
        show: Show | None = None,
        artnet: ArtNetEngine | None = None,
        audio: Any | None = None,
        video: Any | None = None,
        preload_cap: int = DEFAULT_PRELOAD_CAP,
        clock_ns: Callable[[], int] = time.monotonic_ns,
    ) -> None:
        self._show = show if show is not None else Show()
        self._artnet = artnet
        self._audio = audio
        self._video = video
        self._joystick: Any = None
        self._light_cue_seq: int = 0
        self._preload_cap = max(2, int(preload_cap))
        self._clock_ns = clock_ns

        self._runtimes: dict[str, CueRuntime] = {}
        self._preload_lru: OrderedDict[str, None] = OrderedDict()
        self._standby_cue_id: str | None = self._first_cue_id()
        self._lock = threading.RLock()

        self._last_go_ns: int = 0
        self._last_panic_ns: int = 0
        self._panic_deadline_ns: int = 0
        self._panic_restore_cues: list[tuple[str, CueState, int, int, bool, str | None]] = []
        self._audition_mode: bool = False
        self._stage_blackout: bool = False
        self._playlist_parents: dict[str, str] = {}  # child_cue_id -> group_cue_id
        self._playlist_pass_steps: dict[str, int] = {}  # recursion guard for 0ms loops
        self._standby_changed_during_trigger: bool = False
        self._special_started_ns: dict[str, int] = {}  # special_id -> activation timestamp

        self._status_notices: list[str] = []
        self._on_state_change: Callable[[str], None] | None = None
        self._on_notice: Callable[[str], None] | None = None

        if self._standby_cue_id:
            self.load_cue(self._standby_cue_id)
        self.preload_hotkey_cues()

    def set_joystick_engine(self, joystick: Any) -> None:
        """Attach JoystickEngine for cue-level Followspot arming & panic disarm."""
        self._joystick = joystick

    @property
    def show(self) -> Show:
        return self._show

    def set_show(self, show: Show, project_root: Path | None = None) -> None:
        """Bind a new Show model and reset standby to the first cue."""
        self.hard_blackout()
        self._show = show
        self._runtimes.clear()
        self._preload_lru.clear()
        self._playlist_parents.clear()
        self._playlist_pass_steps.clear()
        self._special_started_ns.clear()
        self._light_cue_seq = 0
        self._last_go_ns = 0
        self._last_panic_ns = 0
        self._panic_deadline_ns = 0
        self._panic_restore_cues.clear()
        self._standby_changed_during_trigger = False
        self._standby_cue_id = self._first_cue_id()
        if self._artnet is not None:
            if hasattr(self._artnet, "reset_for_show"):
                self._artnet.reset_for_show(show)
            else:
                self._artnet.clear_special_lx()
                self._artnet.configure_from_show(show)
        if self._audio is not None:
            self._audio.configure(show, project_root=project_root)
        if self._video is not None:
            self._video.configure(show, project_root=project_root)
        if self._standby_cue_id:
            self.load_cue(self._standby_cue_id)
        self.preload_hotkey_cues()

    def preload_hotkey_cues(self) -> None:
        """Keep every armed cue with an assigned hotkey pre-loaded."""
        for cue in self._show.cues:
            if cue.armed and cue.hotkey:
                self.load_cue(cue.id)

    def set_callbacks(
        self,
        on_state_change: Callable[[str], None] | None = None,
        on_notice: Callable[[str], None] | None = None,
    ) -> None:
        self._on_state_change = on_state_change
        self._on_notice = on_notice

    @property
    def standby_cue_id(self) -> str | None:
        return self._standby_cue_id

    @property
    def audition_mode(self) -> bool:
        return self._audition_mode

    def set_audition_mode(self, enabled: bool) -> None:
        self._audition_mode = bool(enabled)
        self._emit_notice(f"Audition / Blind mode {'ON' if enabled else 'OFF'}")

    @property
    def stage_blackout(self) -> bool:
        return self._stage_blackout

    def toggle_blackout(self) -> bool:
        self._stage_blackout = not self._stage_blackout
        if self._artnet is not None:
            self._artnet.set_stage_blackout(self._stage_blackout)
        if self._audio is not None:
            self._audio.set_stage_muted(self._stage_blackout)
        if self._video is not None:
            self._video.set_stage_blackout(self._stage_blackout)
        self._emit_notice(f"Stage Blackout {'ACTIVE' if self._stage_blackout else 'CLEARED'}")
        return self._stage_blackout

    def get_runtime(self, cue_id: str) -> CueRuntime:
        rt = self._runtimes.get(cue_id)
        if rt is None:
            rt = CueRuntime(cue_id=cue_id)
            self._runtimes[cue_id] = rt
        return rt

    def get_state(self, cue_id: str) -> CueState:
        return self.get_runtime(cue_id).state

    def active_cue_ids(self) -> list[str]:
        """Return cue IDs currently in PRE_WAIT, RUNNING, PAUSED, or POST_WAIT."""
        active_states = {CueState.PRE_WAIT, CueState.RUNNING, CueState.PAUSED, CueState.POST_WAIT}
        return [cid for cid, rt in self._runtimes.items() if rt.state in active_states]

    def set_standby(self, cue_id: str | None) -> None:
        self._standby_changed_during_trigger = True
        if cue_id is None or self._show.get_cue(cue_id) is None:
            self._standby_cue_id = None
            return
        self._standby_cue_id = cue_id
        self.load_cue(cue_id)
        self._emit_state(cue_id)

    def move_standby(self, delta: int) -> str | None:
        if not self._show.cues:
            self._standby_cue_id = None
            return None
        idx = self._show.cue_index(self._standby_cue_id)
        idx = 0 if idx < 0 else max(0, min(len(self._show.cues) - 1, idx + delta))
        target = self._show.cues[idx].id
        self.set_standby(target)
        return target

    def jump_to_cue_number(self, number: str) -> str | None:
        target_num = number.strip()
        for cue in self._show.cues:
            if cue.number.strip() == target_num:
                self.set_standby(cue.id)
                return cue.id
        self._emit_notice(f"Cue '{target_num}' not found")
        return None

    def load_cue(self, cue_id: str, _visited: set[str] | None = None) -> CueState:
        """Pre-arm a cue into memory (plus timeline children and follow/auto-continue chains)."""
        visited = set() if _visited is None else _visited
        if cue_id in visited:
            return self.get_state(cue_id)
        visited.add(cue_id)

        cue = self._show.get_cue(cue_id)
        if cue is None:
            return CueState.ERROR
        rt = self.get_runtime(cue_id)
        if rt.state not in (CueState.PRE_WAIT, CueState.RUNNING, CueState.PAUSED, CueState.POST_WAIT):
            rt.state = CueState.LOADING
            self._touch_preload_lru(cue_id)
            if isinstance(cue, (AudioCue, VideoCue)) and self._audio is not None:
                self._audio.load_cue(cue, audition=self._audition_mode)
            rt.state = CueState.LOADED
            self._emit_state(cue_id)

        # Recursively preload children of Timeline (simultaneous) groups
        if isinstance(cue, GroupCue):
            gmode = normalize_group_mode(getattr(cue, "mode", GroupMode.TIMELINE.value))
            if gmode == GroupMode.TIMELINE.value:
                for child_id in cue.children:
                    child = self._show.get_cue(child_id)
                    if child is not None and child.armed:
                        self.load_cue(child_id, _visited=visited)

        # Recursively preload Auto-Continue / Auto-Follow chain
        if cue.follow_mode in (FollowMode.AUTO_CONTINUE.value, FollowMode.AUTO_FOLLOW.value):
            nxt = self._find_next_cue(cue.id, require_armed=True)
            if nxt is not None:
                self.load_cue(nxt.id, _visited=visited)

        return rt.state

    def unload_cue(self, cue_id: str, force: bool = False) -> None:
        cue = self._show.get_cue(cue_id)
        if not force and cue is not None and cue.hotkey:
            return
        rt = self.get_runtime(cue_id)
        if rt.state in (CueState.LOADED, CueState.COMPLETED, CueState.STOPPED):
            rt.state = CueState.UNLOADED
            self._preload_lru.pop(cue_id, None)
            if self._audio is not None:
                self._audio.unload_cue(cue_id)
            self._emit_state(cue_id)

    def _touch_preload_lru(self, cue_id: str) -> None:
        if cue_id in self._preload_lru:
            self._preload_lru.move_to_end(cue_id)
        else:
            self._preload_lru[cue_id] = None

        checked = 0
        while len(self._preload_lru) > self._preload_cap and checked < len(self._preload_lru):
            evict_id, _ = next(iter(self._preload_lru.items()))
            if evict_id == self._standby_cue_id:
                self._preload_lru.move_to_end(evict_id)
                checked += 1
                continue
            cue = self._show.get_cue(evict_id)
            rt = self.get_runtime(evict_id)
            if cue and cue.hotkey:
                self._preload_lru.move_to_end(evict_id)
                checked += 1
                continue
            if rt.state in (CueState.LOADED, CueState.COMPLETED, CueState.STOPPED):
                rt.state = CueState.UNLOADED
                self._preload_lru.pop(evict_id, None)
                if self._audio is not None:
                    self._audio.unload_cue(evict_id)
            else:
                self._preload_lru.pop(evict_id, None)

    def go(self) -> str | None:
        """Execute GO (Spacebar) on standby cue with double-tap debounce and truth-table rules."""
        now = self._clock_ns()
        debounce_ns = max(0, int(self._show.settings.go_debounce_ms)) * 1_000_000
        if self._last_go_ns and (now - self._last_go_ns) < debounce_ns:
            self._emit_notice("GO debounced (double-tap guard)")
            return None
        self._last_go_ns = now

        if not self._standby_cue_id:
            return None

        cue = self._show.get_cue(self._standby_cue_id)
        if cue is None:
            return None

        if not cue.armed:
            if cue.skip_if_disarmed:
                next_armed = self._find_next_cue(cue.id, require_armed=True)
                if next_armed is None:
                    self._standby_cue_id = None
                    return None
                cue = next_armed
            else:
                next_cue = self._find_next_cue(cue.id, require_armed=False)
                self._standby_cue_id = next_cue.id if next_cue else None
                if self._standby_cue_id:
                    self.load_cue(self._standby_cue_id)
                self._emit_notice(f"Safety hold on disarmed cue {cue.number}; stepped standby")
                return None

        self._standby_changed_during_trigger = False
        fired_id = self._trigger_cue(cue, source="go", audition=self._audition_mode, now_ns=now)
        if not self._standby_changed_during_trigger:
            self._advance_standby_after_go(cue)
        return fired_id

    def trigger_out_of_band(self, cue_id: str, source: str = "hotkey", audition: bool | None = None) -> str | None:
        if self._show.get_special_lx(cue_id) is not None:
            self.toggle_special_lx(cue_id, source=source)
            return cue_id
        cue = self._show.get_cue(cue_id)
        if cue is None:
            return None
        if not cue.armed:
            self._emit_notice(f"Ignored {source} trigger on disarmed cue {cue.number}")
            return None
        use_audition = self._audition_mode if audition is None else audition
        return self._trigger_cue(cue, source=source, audition=use_audition, now_ns=self._clock_ns())

    def toggle_special_lx(self, special_id: str, source: str = "ui") -> bool:
        """Toggle a Special LX overlay ON or OFF. Returns new active state."""
        if self.is_special_lx_active(special_id):
            self.deactivate_special_lx(special_id, source=source)
            return False
        return self.activate_special_lx(special_id, source=source)

    def activate_special_lx(self, special_id: str, source: str = "ui") -> bool:
        """Latch a Special LX overlay ON (ignores Stop, Panic, Blackout, and Cue List changes)."""
        sp = self._show.get_special_lx(special_id)
        if sp is None:
            return False
        now = self._clock_ns()
        if self._artnet is not None:
            self._artnet.set_special_lx_active(
                sp.id,
                True,
                target_states=sp.fixture_states,
                fade_time_ms=max(0, int(sp.duration_ms)),
                fade_curve=sp.fade_curve,
                now_ns=now,
            )
        self._special_started_ns[sp.id] = now
        self._emit_notice(f"Special LX ON: {sp.name} ({source})")
        self._emit_state(sp.id)
        return True

    def deactivate_special_lx(self, special_id: str, source: str = "ui") -> bool:
        """Release a Special LX overlay and smoothly restore underlying channels."""
        sp = self._show.get_special_lx(special_id)
        now = self._clock_ns()
        dur = max(0, int(sp.duration_ms)) if sp is not None else 0
        curve = sp.fade_curve if sp is not None else FadeCurve.S_CURVE.value
        if self._artnet is not None:
            self._artnet.set_special_lx_active(
                special_id,
                False,
                target_states=None,
                fade_time_ms=dur,
                fade_curve=curve,
                now_ns=now,
            )
        self._special_started_ns.pop(special_id, None)
        if sp is not None:
            self._emit_notice(f"Special LX OFF: {sp.name} ({source})")
        self._emit_state(special_id)
        return False

    def is_special_lx_active(self, special_id: str) -> bool:
        """Return True if the given Special LX is currently active."""
        if self._artnet is not None:
            return self._artnet.is_special_lx_active(special_id)
        return special_id in self._special_started_ns

    def active_special_lx_ids(self) -> list[str]:
        """Return IDs of currently active Special LX overlays in trigger order."""
        if self._artnet is not None:
            return [sid for sid in self._artnet.active_special_lx_ids() if self._show.get_special_lx(sid) is not None]
        return [sid for sid in self._special_started_ns if self._show.get_special_lx(sid) is not None]

    def special_lx_elapsed_ms(self, special_id: str, now_ns: int | None = None) -> int:
        """Return elapsed milliseconds since this Special LX was toggled ON."""
        started = self._special_started_ns.get(special_id)
        if started is None:
            return 0
        now = self._clock_ns() if now_ns is None else now_ns
        return max(0, int((now - started) // 1_000_000))

    def preview_cue(self, cue_id: str) -> str | None:
        """Preview / Audition cue (V) locally without Stage Output or Art-Net."""
        cue = self._show.get_cue(cue_id)
        if cue is None:
            return None
        rt = self.get_runtime(cue_id)
        if rt.state in (CueState.PRE_WAIT, CueState.RUNNING, CueState.PAUSED, CueState.POST_WAIT):
            self.stop_cue(cue_id, auto_load=False)
        return self._trigger_cue(cue, source="preview", audition=True, now_ns=self._clock_ns())

    def fade_stop_cue(self, cue_id: str, duration_ms: int | None = None) -> None:
        """Fade out a single active cue using the show's panic_fade_ms, then stop it."""
        dur = int(self._show.settings.panic_fade_ms if duration_ms is None else duration_ms)
        if dur <= 0:
            self.stop_cue(cue_id)
            return
        cue = self._show.get_cue(cue_id)
        if cue is None:
            self.stop_cue(cue_id)
            return
        if isinstance(cue, GroupCue):
            any_faded = False
            for child_id in cue.children:
                c_rt = self.get_runtime(child_id)
                if c_rt.state in (CueState.PRE_WAIT, CueState.RUNNING, CueState.PAUSED, CueState.POST_WAIT):
                    self.fade_stop_cue(child_id, duration_ms=dur)
                    any_faded = True
            if not any_faded:
                self.stop_cue(cue_id)
            return
        faded = False
        if isinstance(cue, (AudioCue, VideoCue)) and self._audio is not None:
            faded = bool(
                self._audio.start_fade(
                    cue_id,
                    target_db=-80.0,
                    duration_ms=dur,
                    curve=FadeCurve.S_CURVE.value,
                    stop_when_done=True,
                )
            ) or faded
        if isinstance(cue, (VideoCue, ImageCue, TextCue)) and self._video is not None:
            faded = bool(
                self._video.start_fade(
                    cue_id,
                    target_opacity=0.0,
                    duration_ms=dur,
                    curve=FadeCurve.S_CURVE.value,
                    stop_when_done=True,
                )
            ) or faded
        if not faded:
            self.stop_cue(cue_id)

    def stop_cue(self, cue_id: str, auto_load: bool = True) -> None:
        rt = self.get_runtime(cue_id)
        rt.state = CueState.STOPPED
        rt.joystick_off_seq = 0
        cue = self._show.get_cue(cue_id)
        if isinstance(cue, GroupCue):
            for child_id in cue.children:
                self._playlist_parents.pop(child_id, None)
                c_rt = self.get_runtime(child_id)
                if c_rt.state in (CueState.PRE_WAIT, CueState.RUNNING, CueState.PAUSED, CueState.POST_WAIT):
                    self.stop_cue(child_id, auto_load=auto_load)
        if self._artnet is not None:
            self._artnet.stop_cue(cue_id)
        if self._audio is not None:
            self._audio.stop_cue(cue_id)
        if self._video is not None:
            self._video.stop_cue(cue_id)
        self._emit_state(cue_id)
        if auto_load and cue is not None:
            self.load_cue(cue_id)

    def seek_cue(self, cue_id: str, pos_ms: float) -> None:
        """Seek/scrub cue playback and sync CueEngine phase_start_ns + Active Cues timer."""
        now = self._clock_ns()
        cue = self._show.get_cue(cue_id)
        rt = self.get_runtime(cue_id)
        clamped = max(0.0, float(pos_ms))
        if cue is not None:
            start_ms = float(getattr(cue, "start_time_ms", 0) or 0)
            rate = max(0.1, float(getattr(cue, "playback_rate", 1.0) or 1.0))
            wall_elapsed_ms = max(0.0, (clamped - start_ms) / rate)
            if rt.state == CueState.RUNNING:
                rt.phase_start_ns = now - int(wall_elapsed_ms * 1_000_000)
            elif rt.state == CueState.PAUSED:
                rt.paused_elapsed_ns = int(wall_elapsed_ms * 1_000_000)
        if self._audio is not None:
            self._audio.seek_ms(cue_id, clamped)
        if self._video is not None and hasattr(self._video, "seek_ms"):
            rate = max(0.1, float(getattr(cue, "playback_rate", 1.0) or 1.0)) if cue is not None else 1.0
            self._video.seek_ms(cue_id, clamped, rate=rate)

    def pause_resume_cue(self, cue_id: str) -> CueState:
        now = self._clock_ns()
        rt = self.get_runtime(cue_id)
        cue = self._show.get_cue(cue_id)
        if rt.state == CueState.RUNNING:
            rt.paused_elapsed_ns = max(0, now - rt.phase_start_ns)
            rt.state = CueState.PAUSED
            if isinstance(cue, GroupCue):
                for child_id in cue.children:
                    if self.get_state(child_id) == CueState.RUNNING:
                        self.pause_resume_cue(child_id)
            if self._artnet is not None and not self._audition_mode:
                if isinstance(cue, ChaseCue):
                    self._artnet.pause_chase_cue(cue_id, now)
                else:
                    self._artnet.pause_cue(cue_id, now)
            if self._audio is not None:
                self._audio.pause_cue(cue_id)
            if self._video is not None:
                self._video.pause_cue(cue_id)
            self._emit_state(cue_id)
        elif rt.state == CueState.PAUSED:
            rt.phase_start_ns = now - rt.paused_elapsed_ns
            rt.state = CueState.RUNNING
            if isinstance(cue, GroupCue):
                for child_id in cue.children:
                    if self.get_state(child_id) == CueState.PAUSED:
                        self.pause_resume_cue(child_id)
            if self._artnet is not None and not self._audition_mode:
                if isinstance(cue, ChaseCue):
                    self._artnet.resume_chase_cue(cue_id, now)
                else:
                    self._artnet.resume_cue(cue_id, now)
            if self._audio is not None:
                self._audio.resume_cue(cue_id)
            if self._video is not None:
                self._video.resume_cue(cue_id)
            self._emit_state(cue_id)
        return rt.state

    def panic(self) -> str:
        """Handle Escape: single-press smooth fade-out; double-press <500ms hard blackout."""
        now = self._clock_ns()
        is_double = self._last_panic_ns and (now - self._last_panic_ns) <= DOUBLE_PANIC_WINDOW_NS
        self._last_panic_ns = now

        if is_double:
            blackout_lx = bool(getattr(self._show.settings, "double_esc_blackout_lights", False))
            self.hard_blackout(include_lights=blackout_lx)
            if blackout_lx:
                self._emit_notice("EMERGENCY HARD BLACKOUT (Double-Escape)")
                return "hard_blackout"
            self._emit_notice("HARD STOP — Lights Ignored (Double-Escape)")
            return "hard_stop_ignore_lights"

        fade_ms = max(0, int(self._show.settings.panic_fade_ms))
        self._panic_deadline_ns = now + fade_ms * 1_000_000
        self._panic_restore_cues = []
        for cid in list(self.active_cue_ids()):
            rt = self.get_runtime(cid)
            self._panic_restore_cues.append(
                (cid, rt.state, rt.phase_start_ns, rt.paused_elapsed_ns, rt.audition, rt.active_group_id)
            )
        if self._artnet is not None:
            self._artnet.panic_fade(fade_ms, now)
        if self._joystick is not None:
            self._joystick.on_panic()
        if self._audio is not None:
            self._audio.panic_fade(fade_ms)
        if self._video is not None:
            self._video.panic_fade(fade_ms)
        for cid in list(self.active_cue_ids()):
            rt = self.get_runtime(cid)
            rt.state = CueState.STOPPED
            self._emit_state(cid)
            self.load_cue(cid)
        self._emit_notice(f"PANIC fade-out ({fade_ms} ms)")
        return "fade_out"

    def cancel_panic(self) -> bool:
        """Cancel an active panic fade-out and restore previously playing cues & levels."""
        if not self._panic_restore_cues or (self._panic_deadline_ns and self._clock_ns() >= self._panic_deadline_ns):
            self._panic_restore_cues.clear()
            self._panic_deadline_ns = 0
            return False
        if self._artnet is not None and hasattr(self._artnet, "cancel_panic"):
            self._artnet.cancel_panic()
        if self._audio is not None and hasattr(self._audio, "cancel_panic"):
            self._audio.cancel_panic()
        if self._video is not None and hasattr(self._video, "cancel_panic"):
            self._video.cancel_panic()
        for cid, state, phase_start_ns, paused_elapsed_ns, audition, active_group_id in self._panic_restore_cues:
            rt = self.get_runtime(cid)
            rt.state = state
            rt.phase_start_ns = phase_start_ns
            rt.paused_elapsed_ns = paused_elapsed_ns
            rt.audition = audition
            rt.active_group_id = active_group_id
            self._emit_state(cid)
        self._panic_restore_cues.clear()
        self._panic_deadline_ns = 0
        self._emit_notice("PANIC cancelled — restored previous cues & levels")
        return True

    def hard_blackout(self, include_lights: bool = True) -> None:
        self._panic_restore_cues.clear()
        self._panic_deadline_ns = 0
        if self._artnet is not None:
            if include_lights:
                self._artnet.hard_blackout()
            elif hasattr(self._artnet, "cancel_panic"):
                self._artnet.cancel_panic()
        if include_lights and self._joystick is not None:
            self._joystick.on_panic()
        if self._audio is not None:
            self._audio.hard_stop_all()
        if self._video is not None:
            self._video.hard_blackout()
        for cid in list(self.active_cue_ids()):
            cue = self._show.get_cue(cid)
            if not include_lights and isinstance(cue, (LightCue, ChaseCue)):
                continue
            rt = self.get_runtime(cid)
            rt.state = CueState.STOPPED
            self._emit_state(cid)
            self.load_cue(cid)

    def tick(self, now_ns: int | None = None) -> None:
        """Advance timers for PRE_WAIT, RUNNING, POST_WAIT, Audio 50Hz, Video, and Devamp."""
        now = self._clock_ns() if now_ns is None else now_ns

        if self._audio is not None:
            devamped = self._audio.tick_50hz(now)
            for cid in devamped:
                cue = self._show.get_cue(cid)
                rt = self.get_runtime(cid)
                if cue is not None:
                    self._audio.stop_cue(cid)
                    self._complete_cue(cue, rt, now)

        if self._video is not None:
            self._video.tick(now)

        for cid in list(self._runtimes.keys()):
            rt = self._runtimes[cid]
            cue = self._show.get_cue(cid)
            if cue is None:
                continue

            if rt.state == CueState.PRE_WAIT:
                elapsed_ms = (now - rt.phase_start_ns) / 1_000_000.0
                if elapsed_ms >= cue.pre_wait_ms:
                    self._enter_running(cue, rt, now)

            elif rt.state == CueState.RUNNING:
                elapsed_ms = (now - rt.phase_start_ns) / 1_000_000.0
                if cue.follow_mode == FollowMode.AUTO_CONTINUE.value and not rt.follow_fired:
                    rt.follow_fired = True
                    self._trigger_follow_after(cue, now)
                eff_dur_ms = effective_cue_duration_ms(cue)
                if (
                    isinstance(cue, (VideoCue, ImageCue, TextCue))
                    and self._video is not None
                    and not rt.fade_out_started
                    and getattr(cue, "fade_out_ms", 0) > 0
                    and eff_dur_ms > 0
                ):
                    fo_ms = min(int(cue.fade_out_ms), int(eff_dur_ms))
                    if elapsed_ms >= max(0, eff_dur_ms - fo_ms):
                        rt.fade_out_started = True
                        self._video.start_fade(
                            cue.id,
                            target_opacity=0.0,
                            duration_ms=fo_ms,
                            curve=FadeCurve.S_CURVE.value,
                            stop_when_done=True,
                        )
                is_looping_audio = isinstance(cue, AudioCue) and cue.loop_enabled
                if eff_dur_ms > 0 and elapsed_ms >= eff_dur_ms and not is_looping_audio:
                    if rt.joystick_off_seq:
                        seq = rt.joystick_off_seq
                        rt.joystick_off_seq = 0
                        if self._joystick is not None and not rt.audition and seq == self._light_cue_seq:
                            self._joystick.apply_cue_armed(False, cue_id=cue.id)
                    if cue.post_wait_ms > 0:
                        rt.state = CueState.POST_WAIT
                        rt.phase_start_ns = now
                        self._emit_state(cid)
                    else:
                        self._complete_cue(cue, rt, now)

            elif rt.state == CueState.POST_WAIT:
                elapsed_ms = (now - rt.phase_start_ns) / 1_000_000.0
                if elapsed_ms >= cue.post_wait_ms:
                    self._complete_cue(cue, rt, now)

    def _trigger_cue(self, cue: BaseCue, source: str, audition: bool, now_ns: int) -> str:
        self._panic_restore_cues.clear()
        self._panic_deadline_ns = 0
        rt = self.get_runtime(cue.id)
        rt.started_ns = now_ns
        rt.audition = audition
        rt.follow_fired = False
        rt.fade_out_started = False
        rt.error_message = None

        if cue.pre_wait_ms > 0:
            rt.state = CueState.PRE_WAIT
            rt.phase_start_ns = now_ns
            self._emit_state(cue.id)
            return cue.id

        self._enter_running(cue, rt, now_ns)
        if (
            cue.follow_mode == FollowMode.AUTO_CONTINUE.value
            and source in ("go", "follow")
            and not rt.follow_fired
        ):
            rt.follow_fired = True
            self._trigger_follow_after(cue, now_ns)
        return cue.id

    def _enter_running(self, cue: BaseCue, rt: CueRuntime, now_ns: int) -> None:
        rt.state = CueState.RUNNING
        rt.phase_start_ns = now_ns

        if isinstance(cue, LightCue):
            if self._artnet is not None and not self._audition_mode:
                eff_fade = int(cue.duration_ms) if int(getattr(cue, "duration_ms", 0) or 0) > 0 else int(getattr(cue, "fade_time_ms", 0) or 0)
                self._artnet.trigger_light_cue(
                    cue.id,
                    cue.fixture_states,
                    fade_time_ms=eff_fade,
                    fade_curve=cue.fade_curve,
                    now_ns=now_ns,
                )
            self._stop_running_chases(exclude_id=cue.id, now_ns=now_ns)
        elif isinstance(cue, ChaseCue):
            self._stop_running_chases(exclude_id=cue.id, now_ns=now_ns)
            if self._artnet is not None and not self._audition_mode:
                self._artnet.trigger_chase_cue(
                    cue.id,
                    cue.steps,
                    step_duration_ms=cue.step_duration_ms,
                    crossfade_ms=cue.crossfade_ms,
                    fade_curve=cue.fade_curve,
                    now_ns=now_ns,
                )
        elif isinstance(cue, AudioCue):
            if self._audio is not None:
                self._audio.start_cue(cue, audition=self._audition_mode)
                cur_pos = self._audio.query_position_ms(cue.id)
                start_ms = float(getattr(cue, "start_time_ms", 0) or 0)
                if cur_pos > start_ms + 1.0:
                    rate = max(0.1, float(getattr(cue, "playback_rate", 1.0) or 1.0))
                    rt.phase_start_ns = now_ns - int(((cur_pos - start_ms) / rate) * 1_000_000)
        elif isinstance(cue, VideoCue):
            if self._video is not None:
                self._video.start_video_cue(cue, audition=self._audition_mode)
            if self._audio is not None:
                self._audio.start_cue(cue, audition=self._audition_mode)
                cur_pos = self._audio.query_position_ms(cue.id)
                start_ms = float(getattr(cue, "start_time_ms", 0) or 0)
                if cur_pos > start_ms + 1.0:
                    rate = max(0.1, float(getattr(cue, "playback_rate", 1.0) or 1.0))
                    rt.phase_start_ns = now_ns - int(((cur_pos - start_ms) / rate) * 1_000_000)
        elif isinstance(cue, ImageCue):
            if self._video is not None:
                self._video.start_image_cue(cue, audition=self._audition_mode)
        elif isinstance(cue, TextCue):
            if self._video is not None:
                self._video.start_text_cue(cue, audition=self._audition_mode)
        elif isinstance(cue, FadeCue):
            self._execute_fade_cue(cue)
        elif isinstance(cue, DevampCue):
            self._execute_devamp_cue(cue, now_ns)
        elif isinstance(cue, OscCue):
            from core.osc_midi import send_osc_udp

            patch = (self._show.settings.osc_patches or {}).get(cue.osc_patch) or {"host": "127.0.0.1", "port": 53000}
            send_osc_udp(str(patch.get("host", "127.0.0.1")), int(patch.get("port", 53000)), cue.osc_address, cue.osc_args)
        elif cue.type == "start" and cue.target_cue_id:
            offset = int(getattr(cue, "start_offset_ms", 0) or 0)
            target = self._show.get_cue(cue.target_cue_id)
            if isinstance(target, AudioCue) and self._audio is not None and offset > 0 and target.armed:
                self._audio.start_cue(target, audition=self._audition_mode, start_offset_ms=offset)
                self.get_runtime(target.id).state = CueState.RUNNING
                self.get_runtime(target.id).phase_start_ns = now_ns
            else:
                self.trigger_out_of_band(cue.target_cue_id, source="start_cue", audition=self._audition_mode)
            if getattr(cue, "advance_standby", False):
                nxt = self._find_next_cue(cue.target_cue_id, require_armed=False)
                if nxt:
                    self.set_standby(nxt.id)
        elif cue.type == "load" and cue.target_cue_id:
            self.load_cue(cue.target_cue_id)
        elif cue.type == "stop" and cue.target_cue_id:
            self.stop_cue(cue.target_cue_id)
        elif cue.type == "goto" and cue.target_cue_id:
            self.set_standby(cue.target_cue_id)
        elif isinstance(cue, GroupCue):
            self._execute_group(cue, self._audition_mode, now_ns)

        rt.joystick_off_seq = 0
        if self._joystick is not None and not self._audition_mode and isinstance(cue, LightCue):
            self._light_cue_seq += 1
            seq = self._light_cue_seq
            if bool(getattr(cue, "joystick_armed", False)):
                self._joystick.apply_cue_armed(True, cue_id=cue.id)
            else:
                eff_dur = effective_cue_duration_ms(cue)
                if eff_dur <= 0:
                    self._joystick.apply_cue_armed(False, cue_id=cue.id)
                else:
                    # Wait until this off-cue's duration finishes before disarming Joystick
                    rt.joystick_off_seq = seq

        self._emit_state(cue.id)
        if cue.duration_ms == 0 and cue.post_wait_ms == 0 and cue.type in (
            "start",
            "load",
            "stop",
            "goto",
            "memo",
            "devamp",
            "osc",
            "light",
            "fade",
        ):
            self._complete_cue(cue, rt, now_ns)

    def _stop_running_chases(self, exclude_id: str | None = None, now_ns: int | None = None) -> None:
        now = self._clock_ns() if now_ns is None else now_ns
        for cid in list(self.active_cue_ids()):
            if cid == exclude_id:
                continue
            c = self._show.get_cue(cid)
            if isinstance(c, ChaseCue):
                rt = self.get_runtime(cid)
                rt.state = CueState.COMPLETED
                self._emit_state(cid)
                self.load_cue(cid)

    def _execute_fade_cue(self, cue: FadeCue) -> None:
        if not cue.target_cue_id:
            return
        target = self._show.get_cue(cue.target_cue_id)
        if target is None:
            return
        dur = max(0, int(cue.duration_ms))
        aud_params = dict(getattr(cue, "audio_params", None) or {})
        vid_params = dict(getattr(cue, "video_params", None) or {})
        aud_db = aud_params.get("gain_db", cue.audio_volume_db)
        vid_op = vid_params.get("opacity", cue.video_opacity)
        if not aud_params and not vid_params and aud_db is None and vid_op is None:
            aud_db = -60.0
            vid_op = 0.0

        targets: list[BaseCue] = []
        seen: set[str] = set()

        def _collect(c: BaseCue) -> None:
            if c.id in seen:
                return
            seen.add(c.id)
            if isinstance(c, GroupCue):
                for cid in c.children:
                    child = self._show.get_cue(cid)
                    if child is not None:
                        _collect(child)
            else:
                targets.append(c)

        _collect(target)
        for t in targets:
            if isinstance(t, (AudioCue, VideoCue)) and self._audio is not None and (aud_params or aud_db is not None):
                self._audio.start_fade(
                    t.id,
                    target_db=float(aud_db) if aud_db is not None else None,
                    duration_ms=dur,
                    curve=cue.fade_curve,
                    relative=cue.audio_relative,
                    stop_when_done=cue.stop_target_when_done,
                    target_params=aud_params or None,
                )
            if isinstance(t, (VideoCue, ImageCue, TextCue)) and self._video is not None and (vid_params or vid_op is not None):
                self._video.start_fade(
                    t.id,
                    target_opacity=float(vid_op) if vid_op is not None else None,
                    duration_ms=dur,
                    curve=cue.fade_curve,
                    stop_when_done=cue.stop_target_when_done,
                    target_params=vid_params or None,
                )

    def _execute_devamp_cue(self, cue: DevampCue, now_ns: int) -> None:
        if not cue.target_cue_id:
            return
        target = self._show.get_cue(cue.target_cue_id)
        if isinstance(target, AudioCue) and self._audio is not None:
            if not self._audio.arm_devamp(target.id):
                return
            if cue.mode == "start_next_at_slice":
                self._trigger_follow_after(cue, now_ns)

    def _execute_group(self, group: GroupCue, audition: bool, now_ns: int) -> None:
        if not group.children:
            self._complete_cue(group, self.get_runtime(group.id), now_ns)
            return
        mode = normalize_group_mode(group.mode)
        if mode == GroupMode.TIMELINE.value:
            active_any = False
            for child_id in group.children:
                child = self._show.get_cue(child_id)
                if child and child.armed:
                    self.get_runtime(child.id).active_group_id = group.id
                    self._trigger_cue(child, source="group", audition=audition, now_ns=now_ns)
                    if self.get_state(child.id) in (
                        CueState.PRE_WAIT,
                        CueState.RUNNING,
                        CueState.POST_WAIT,
                    ):
                        active_any = True
            if not active_any:
                self._complete_cue(group, self.get_runtime(group.id), now_ns)
        elif mode == GroupMode.FIRE_FIRST_AND_ENTER.value:
            first = self._show.get_cue(group.children[0])
            if first and first.armed:
                self._trigger_cue(first, source="group", audition=audition, now_ns=now_ns)
            if len(group.children) > 1:
                self.set_standby(group.children[1])
        elif mode == GroupMode.PLAYLIST.value:
            started = False
            for child_id in group.children:
                child = self._show.get_cue(child_id)
                if child and child.armed:
                    self._playlist_parents[child.id] = group.id
                    self.get_runtime(child.id).active_group_id = group.id
                    self._trigger_cue(child, source="group", audition=audition, now_ns=now_ns)
                    started = True
                    break
            if not started:
                self._complete_cue(group, self.get_runtime(group.id), now_ns)

    def _complete_cue(self, cue: BaseCue, rt: CueRuntime, now_ns: int) -> None:
        rt.state = CueState.COMPLETED
        if isinstance(cue, (VideoCue, ImageCue, TextCue)) and self._video is not None:
            self._video.stop_cue(cue.id)
        if isinstance(cue, FadeCue) and cue.stop_target_when_done and cue.target_cue_id:
            self.stop_cue(cue.target_cue_id, auto_load=False)
        self._emit_state(cue.id)

        # Playlist-sequential group advancement (with optional QLab Playlist loop)
        parent_gid = self._playlist_parents.pop(cue.id, None)
        if parent_gid:
            group = self._show.get_cue(parent_gid)
            if isinstance(group, GroupCue) and cue.id in group.children:
                pos = group.children.index(cue.id)
                next_started = False
                for nxt_id in group.children[pos + 1 :]:
                    nxt = self._show.get_cue(nxt_id)
                    if nxt and nxt.armed:
                        self._playlist_parents[nxt.id] = group.id
                        self.get_runtime(nxt.id).active_group_id = group.id
                        self._trigger_cue(nxt, source="group", audition=self._audition_mode, now_ns=now_ns)
                        next_started = True
                        break
                if not next_started and group.playlist_loop:
                    # Guard against infinite synchronous recursion when all children are 0 ms
                    steps = self._playlist_pass_steps.get(group.id, 0) + 1
                    self._playlist_pass_steps[group.id] = steps
                    if steps > max(1, len(group.children)) + 1:
                        self._playlist_pass_steps.pop(group.id, None)
                        self._emit_notice(f"Stopped looping 0 ms playlist group '{group.name}' (recursion guard)")
                    else:
                        for nxt_id in group.children:
                            nxt = self._show.get_cue(nxt_id)
                            if nxt and nxt.armed:
                                self._playlist_parents[nxt.id] = group.id
                                self.get_runtime(nxt.id).active_group_id = group.id
                                self._trigger_cue(nxt, source="group", audition=self._audition_mode, now_ns=now_ns)
                                next_started = True
                                break
                elif next_started:
                    # Advance pass guard counter if child completed synchronously
                    pass
                if not next_started:
                    self._playlist_pass_steps.pop(group.id, None)
                    g_rt = self.get_runtime(group.id)
                    if g_rt.state == CueState.RUNNING:
                        self._complete_cue(group, g_rt, now_ns)

        # Timeline group auto-complete once all child cues finish
        parent_grp = self._show.parent_group_of(cue.id)
        if parent_grp is not None and normalize_group_mode(parent_grp.mode) == GroupMode.TIMELINE.value:
            g_rt = self.get_runtime(parent_grp.id)
            if g_rt.state == CueState.RUNNING:
                active_states = {CueState.PRE_WAIT, CueState.RUNNING, CueState.PAUSED, CueState.POST_WAIT}
                still_active = any(self.get_state(cid) in active_states for cid in parent_grp.children)
                if not still_active:
                    self._complete_cue(parent_grp, g_rt, now_ns)

        if cue.follow_mode == FollowMode.AUTO_FOLLOW.value:
            self._trigger_follow_after(cue, now_ns)

        # Reset completed cue back to LOADED for immediate retesting during show setup
        if rt.state == CueState.COMPLETED:
            self.load_cue(cue.id)

    def _trigger_follow_after(self, cue: BaseCue, now_ns: int) -> None:
        idx = self._show.cue_index(cue.id)
        if idx < 0:
            return
        skip_ids = set(cue.children) if isinstance(cue, GroupCue) else set()
        for candidate in self._show.cues[idx + 1 :]:
            if candidate.id in skip_ids:
                continue
            if candidate.armed:
                self._trigger_cue(candidate, source="follow", audition=self._audition_mode, now_ns=now_ns)
                return
            if not candidate.skip_if_disarmed:
                self.set_standby(candidate.id)
                return

    def _advance_standby_after_go(self, fired_cue: BaseCue) -> None:
        if isinstance(fired_cue, GroupCue) and normalize_group_mode(fired_cue.mode) == GroupMode.FIRE_FIRST_AND_ENTER.value:
            return
        skip_ids = set(fired_cue.children) if isinstance(fired_cue, GroupCue) else set()
        nxt = self._find_next_cue(fired_cue.id, require_armed=False, skip_ids=skip_ids)
        while nxt is not None and not nxt.armed and nxt.skip_if_disarmed:
            nxt = self._find_next_cue(nxt.id, require_armed=False, skip_ids=skip_ids)
        self._standby_cue_id = nxt.id if nxt else None
        if self._standby_cue_id:
            self.load_cue(self._standby_cue_id)

    def _find_next_cue(
        self, after_cue_id: str, require_armed: bool, skip_ids: set[str] | None = None
    ) -> BaseCue | None:
        idx = self._show.cue_index(after_cue_id)
        if idx < 0:
            return None
        for cue in self._show.cues[idx + 1 :]:
            if skip_ids and cue.id in skip_ids:
                continue
            if not require_armed or cue.armed:
                return cue
        return None

    def _first_cue_id(self) -> str | None:
        return self._show.cues[0].id if self._show.cues else None

    def _emit_state(self, cue_id: str) -> None:
        if self._on_state_change:
            self._on_state_change(cue_id)

    def _emit_notice(self, message: str) -> None:
        self._status_notices.append(message)
        if self._on_notice:
            self._on_notice(message)
