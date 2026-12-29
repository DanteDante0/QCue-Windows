"""Joystick controller profile library and default followspot slot schema."""

from __future__ import annotations

import copy
import json
import sys
import uuid
from pathlib import Path
from typing import Any


def _bundle_root() -> Path:
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return Path(getattr(sys, "_MEIPASS"))
    return Path(__file__).resolve().parent.parent


def _profiles_path() -> Path:
    return _bundle_root() / "fixtures" / "joystick_profiles.json"


def _user_profiles_path() -> Path:
    return Path.home() / ".qcue" / "joystick_profiles.json"


def default_color_steps() -> list[dict[str, Any]]:
    """Default followspot color palette supporting RGBWAUV or single-channel macro values."""
    return [
        {
            "label": "Open White",
            "mode": "rgbwauv",
            "rgbwauv": [255, 255, 255, 255, 0, 0],
            "channel_role": "color_macro",
            "value": 0,
        },
        {
            "label": "Warm CTO",
            "mode": "rgbwauv",
            "rgbwauv": [255, 210, 140, 180, 200, 0],
            "channel_role": "color_macro",
            "value": 32,
        },
        {
            "label": "Red",
            "mode": "rgbwauv",
            "rgbwauv": [255, 0, 0, 0, 0, 0],
            "channel_role": "color_macro",
            "value": 64,
        },
        {
            "label": "Deep Blue",
            "mode": "rgbwauv",
            "rgbwauv": [0, 35, 255, 0, 0, 0],
            "channel_role": "color_macro",
            "value": 128,
        },
    ]


def default_gobo_steps() -> list[dict[str, Any]]:
    """Default gobo/wheel DMX step list (single-channel ranges/values)."""
    return [
        {"label": "Open", "channel_role": "gobo", "value": 0},
        {"label": "Gobo 1", "channel_role": "gobo", "value": 32},
        {"label": "Gobo 2", "channel_role": "gobo", "value": 64},
        {"label": "Gobo Spin", "channel_role": "gobo", "value": 190},
    ]


def default_hot_strobe() -> dict[str, Any]:
    """Default momentary Hot Strobe flash configuration."""
    return {
        "channel_role": "strobe",
        "strobe_value": 210,
        "open_value": 0,
        "use_dimmer": True,
        "dimmer_value": 255,
        "use_color": False,
        "flash_color": [255, 255, 255, 255, 0, 0],
        "mode": "hold",  # "hold" | "toggle"
    }


def user_joystick_profile_ids() -> set[str]:
    """Return IDs of user-created profiles stored in ~/.qcue/joystick_profiles.json."""
    up = _user_profiles_path()
    if not up.exists():
        return set()
    try:
        data = json.loads(up.read_text(encoding="utf-8"))
        return {str(x["id"]) for x in (data.get("profiles") or []) if isinstance(x, dict) and x.get("id")}
    except (OSError, json.JSONDecodeError):
        return set()


def load_joystick_profiles() -> list[dict[str, Any]]:
    """Load bundled + user custom joystick profiles."""
    by_id: dict[str, dict[str, Any]] = {}
    for p in (_profiles_path(), _user_profiles_path()):
        if not p.exists():
            continue
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        for item in data.get("profiles", []) or []:
            if isinstance(item, dict) and item.get("id"):
                by_id[str(item["id"])] = copy.deepcopy(item)
    return list(by_id.values())


def save_user_joystick_profile(profile: dict[str, Any]) -> dict[str, Any]:
    """Save or overwrite a user joystick profile in ~/.qcue/joystick_profiles.json."""
    out = copy.deepcopy(profile)
    pid = str(out.get("id") or "").strip()
    if not pid:
        pid = f"joy_{uuid.uuid4().hex[:8]}"
        out["id"] = pid

    existing: list[dict[str, Any]] = []
    up = _user_profiles_path()
    if up.exists():
        try:
            data = json.loads(up.read_text(encoding="utf-8"))
            existing = [dict(x) for x in (data.get("profiles") or []) if isinstance(x, dict)]
        except (OSError, json.JSONDecodeError):
            existing = []

    merged = [x for x in existing if str(x.get("id")) != pid]
    merged.append(out)
    up.parent.mkdir(parents=True, exist_ok=True)
    up.write_text(json.dumps({"profiles": merged}, indent=2), encoding="utf-8")
    return out


def delete_user_joystick_profile(profile_id: str) -> bool:
    """Remove a user-created joystick profile from ~/.qcue/joystick_profiles.json."""
    up = _user_profiles_path()
    if not up.exists():
        return False
    try:
        data = json.loads(up.read_text(encoding="utf-8"))
        existing = [dict(x) for x in (data.get("profiles") or []) if isinstance(x, dict)]
    except (OSError, json.JSONDecodeError):
        return False
    kept = [x for x in existing if str(x.get("id")) != str(profile_id)]
    if len(kept) == len(existing):
        return False
    up.write_text(json.dumps({"profiles": kept}, indent=2), encoding="utf-8")
    return True


def default_joystick_slot(
    slot_index: int = 1,
    profile: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Create a normalized Followspot Joystick slot configuration dictionary."""
    base_prof = copy.deepcopy(profile) if isinstance(profile, dict) else None
    if base_prof is None:
        all_profs = load_joystick_profiles()
        base_prof = copy.deepcopy(all_profs[0]) if all_profs else {}

    slot: dict[str, Any] = {
        "id": f"spot-{slot_index}",
        "name": f"Followspot {slot_index}",
        "enabled": True,
        "device_id": str(base_prof.get("device_id") or ""),
        "profile_id": str(base_prof.get("id") or "xbox_followspot_std"),
        "auto_link_profile_ids": list(base_prof.get("auto_link_profile_ids") or []),
        "target_channel_num": None,
        "target_group_id": None,
        "control_mode": str(base_prof.get("control_mode") or "relative"),
        "pan_axis": int(base_prof.get("pan_axis", 0) or 0),
        "tilt_axis": int(base_prof.get("tilt_axis", 1) or 1),
        "trigger_dimmer_axis": base_prof.get("trigger_dimmer_axis", 5),
        "trigger_dimmer_invert": bool(base_prof.get("trigger_dimmer_invert", False)),
        "invert_pan": bool(base_prof.get("invert_pan", False)),
        "invert_tilt": bool(base_prof.get("invert_tilt", False)),
        "deadzone": float(base_prof.get("deadzone", 0.10)),
        "pan_offset_bias": 0.0,
        "tilt_offset_bias": 0.0,
        "travel_speed_pct": float(base_prof.get("travel_speed_pct", 35.0)),
        "fine_multiplier": float(base_prof.get("fine_multiplier", 0.25)),
        "boost_multiplier": float(base_prof.get("boost_multiplier", 2.0)),
        "response_curve": float(base_prof.get("response_curve", 2.2)),
        "smoothness": max(0.15, float(base_prof.get("smoothness", 0.65))),
        "pan_min": 0,
        "pan_max": 65535,
        "tilt_min": 0,
        "tilt_max": 65535,
        "hot_strobe": default_hot_strobe(),
        "color_steps": default_color_steps(),
        "gobo_steps": default_gobo_steps(),
        "mappings": copy.deepcopy(base_prof.get("mappings") or []),
    }
    return slot


def apply_profile_to_slot(slot: dict[str, Any], profile: dict[str, Any]) -> None:
    """Apply axis/speed/mapping settings from a joystick profile onto an existing slot."""
    for key in (
        "control_mode",
        "pan_axis",
        "tilt_axis",
        "trigger_dimmer_axis",
        "trigger_dimmer_invert",
        "invert_pan",
        "invert_tilt",
        "deadzone",
        "travel_speed_pct",
        "fine_multiplier",
        "boost_multiplier",
        "response_curve",
    ):
        if key in profile:
            slot[key] = copy.deepcopy(profile[key])
    slot["smoothness"] = max(0.15, float(profile.get("smoothness", slot.get("smoothness", 0.65))))
    slot["profile_id"] = str(profile.get("id") or slot.get("profile_id") or "")
    if "device_id" in profile and profile.get("device_id"):
        slot["device_id"] = str(profile["device_id"])
    if "auto_link_profile_ids" in profile:
        slot["auto_link_profile_ids"] = list(profile.get("auto_link_profile_ids") or [])
    if "mappings" in profile:
        slot["mappings"] = copy.deepcopy(profile["mappings"])
    if "hot_strobe" in profile and isinstance(profile["hot_strobe"], dict):
        hs = default_hot_strobe()
        hs.update(copy.deepcopy(profile["hot_strobe"]))
        slot["hot_strobe"] = hs
    if "color_steps" in profile and isinstance(profile["color_steps"], list):
        slot["color_steps"] = copy.deepcopy(profile["color_steps"])
    if "gobo_steps" in profile and isinstance(profile["gobo_steps"], list):
        slot["gobo_steps"] = copy.deepcopy(profile["gobo_steps"])
