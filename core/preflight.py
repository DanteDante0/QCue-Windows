"""Pre-show Preflight validator checking media, codecs, Art-Net network, and displays."""

from __future__ import annotations

from dataclasses import dataclass
import ipaddress
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Iterable

from core.show_model import Show, resolve_media_path
from media.transcoder import probe_media


UNSUPPORTED_VIDEO_EXTS = frozenset({".hevc", ".h265", ".265"})


@dataclass
class PreflightIssue:
    """Single validation finding surfaced by the Pre-Show Preflight dialog."""

    severity: str  # "error" | "warning" | "info"
    cue_number: str
    message: str


def run_preflight(
    show: Show,
    project_root: str | Path | None = None,
    available_display_count: int | None = None,
    probe_codecs: bool = True,
) -> list[PreflightIssue]:
    """Validate media assets, codecs, Art-Net config, and displays before doors open."""
    issues: list[PreflightIssue] = []

    # 1. Art-Net IP validation
    try:
        ipaddress.ip_address(show.settings.artnet_interface_ip)
    except ValueError:
        issues.append(
            PreflightIssue(
                severity="error",
                cue_number="Settings",
                message=f"Invalid Art-Net interface IP: '{show.settings.artnet_interface_ip}'.",
            )
        )

    for uni_key, target_ip in show.settings.artnet_targets.items():
        try:
            ipaddress.ip_address(target_ip)
        except ValueError:
            issues.append(
                PreflightIssue(
                    severity="error",
                    cue_number=f"Universe {uni_key}",
                    message=f"Invalid Art-Net target IP: '{target_ip}'.",
                )
            )

    # 2. ProjectionSurface display index check
    if available_display_count is not None:
        for surface in show.surfaces:
            if surface.display_index >= available_display_count:
                issues.append(
                    PreflightIssue(
                        severity="warning",
                        cue_number=f"Surface '{surface.name}'",
                        message=(
                            f"Assigned to display_index {surface.display_index}, "
                            f"but only {available_display_count} screen(s) detected."
                        ),
                    )
                )

    # 3. Media paths, .showcue_cache readiness, and H.265 rejection
    ffprobe_bin = shutil.which("ffprobe") if probe_codecs else None
    cache_dir = Path(project_root) / ".showcue_cache" if project_root else None

    for cue in show.cues:
        if cue.type in ("audio", "video", "image"):
            if not cue.file_path:
                issues.append(
                    PreflightIssue(
                        severity="error",
                        cue_number=cue.number or cue.name,
                        message=f"{cue.type.title()} cue '{cue.name}' has no file_path configured.",
                    )
                )
                continue

            resolved = resolve_media_path(cue.file_path, project_root)
            if resolved is None or not resolved.exists():
                issues.append(
                    PreflightIssue(
                        severity="error",
                        cue_number=cue.number or cue.name,
                        message=f"Missing media file: {cue.file_path}",
                    )
                )
                continue

            if cue.type == "video":
                if resolved.suffix.lower() in UNSUPPORTED_VIDEO_EXTS:
                    msg = (
                        "Raw .hevc/.h265 elementary stream has no container index; wrap or re-encode to MP4."
                        if sys.platform == "win32"
                        else "H.265/HEVC is unsupported on Ivy Bridge HD 4000; transcode to H.264."
                    )
                    issues.append(
                        PreflightIssue(
                            severity="error",
                            cue_number=cue.number or cue.name,
                            message=msg,
                        )
                    )
                elif probe_codecs:
                    res = probe_media(resolved)
                    if not res.compatible:
                        issues.append(
                            PreflightIssue(
                                severity="error",
                                cue_number=cue.number or cue.name,
                                message=res.reason,
                            )
                        )

            if cue.type == "audio" and cache_dir is not None:
                if not any(cache_dir.glob(f"{resolved.stem}_*.peaks")) and not cache_dir.exists():
                    issues.append(
                        PreflightIssue(
                            severity="info",
                            cue_number=cue.number or cue.name,
                            message="Waveform .peaks cache not yet generated in .showcue_cache/.",
                        )
                    )

        if cue.type in ("start", "load", "stop", "fade", "devamp", "goto"):
            if not cue.target_cue_id or show.get_cue(cue.target_cue_id) is None:
                issues.append(
                    PreflightIssue(
                        severity="error",
                        cue_number=cue.number or cue.name,
                        message=f"{cue.type.title()} cue '{cue.name}' references missing target_cue_id.",
                    )
                )

    # 4. Trigger Card links validation
    if isinstance(show.cards_grid, dict):
        valid_numbers = {str(c.number or "").strip() for c in show.cues if str(c.number or "").strip()}
        for slot in show.cards_grid.get("slots", []) or []:
            num = str(slot.get("cue_number", "")).strip()
            if not num or num in valid_numbers:
                continue
            r = int(slot.get("row", 0)) + 1
            c = int(slot.get("col", 0)) + 1
            label = str(slot.get("label", "")).strip() or f"Q{num}"
            issues.append(
                PreflightIssue(
                    severity="error",
                    cue_number=f"Card R{r}C{c}",
                    message=f"Card '{label}' references missing cue number '{num}'.",
                )
            )

    return issues


def _probe_video_codec(ffprobe_bin: str, media_path: Path) -> str | None:
    try:
        out = subprocess.check_output(
            [
                ffprobe_bin,
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=codec_name",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(media_path),
            ],
            stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
            timeout=2.0,
            text=True,
        )
        return out.strip().lower() or None
    except (subprocess.SubprocessError, OSError):
        return None


def summarize_issues(issues: Iterable[PreflightIssue]) -> tuple[int, int, int]:
    """Return (errors, warnings, infos) counts."""
    err = warn = info = 0
    for item in issues:
        if item.severity == "error":
            err += 1
        elif item.severity == "warning":
            warn += 1
        else:
            info += 1
    return err, warn, info
