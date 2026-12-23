"""Media codec compatibility probing and background FFmpeg H.264 re-encoder for Ivy Bridge."""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import shutil
import subprocess
import sys
import threading
from typing import Callable


AUDIO_EXTENSIONS = frozenset({".wav", ".mp3", ".flac", ".ogg", ".m4a", ".aac", ".aiff", ".opus"})
VIDEO_EXTENSIONS = frozenset({".mp4", ".mov", ".mkv", ".avi", ".m4v", ".webm", ".hevc", ".h265", ".ts", ".mts"})
IMAGE_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff"})

INCOMPATIBLE_VIDEO_CODECS = frozenset({"hevc", "h265", "vp9", "av1"})
SUPPORTED_HARDWARE_CODECS = frozenset({"h264", "mpeg2video", "vc1", "hap"})
UNSUPPORTED_VIDEO_EXTS = frozenset({".hevc", ".h265", ".265"})


@dataclass
class MediaProbeResult:
    """Hardware-compatibility inspection summary for a media file."""

    compatible: bool
    codec: str = ""
    pix_fmt: str = ""
    width: int = 0
    height: int = 0
    duration_ms: int = 0
    reason: str = ""


def classify_media_extension(path: str | Path) -> str | None:
    """Return 'audio', 'video', 'image', or None for unrecognized extensions."""
    ext = Path(path).suffix.lower()
    if ext in AUDIO_EXTENSIONS:
        return "audio"
    if ext in VIDEO_EXTENSIONS:
        return "video"
    if ext in IMAGE_EXTENSIONS:
        return "image"
    return None


def evaluate_video_compatibility(codec: str, pix_fmt: str = "", ext: str = "") -> tuple[bool, str]:
    """Check video codec compatibility for the current platform."""
    c = (codec or "").strip().lower()
    pf = (pix_fmt or "").strip().lower()
    ext_l = (ext or "").strip().lower()

    # On Windows, modern GPUs / QtMultimedia (Media Foundation / FFmpeg) decode H.265, VP9, and AV1 natively.
    if sys.platform == "win32":
        if ext_l in UNSUPPORTED_VIDEO_EXTS:
            return (
                False,
                "Raw .hevc/.h265 elementary stream has no container index; wrap or re-encode to MP4.",
            )
        return True, f"Compatible on Windows ({c.upper() if c else 'video'})."

    if ext_l in UNSUPPORTED_VIDEO_EXTS or c in ("hevc", "h265"):
        return (
            False,
            "H.265/HEVC has no hardware VA-API decoder on 2012 Intel HD 4000 and will drop frames.",
        )
    if c in ("vp9", "av1"):
        return (
            False,
            f"{c.upper()} has no hardware VA-API decoder on 2012 Intel HD 4000; re-encode to 8-bit H.264.",
        )
    if "10le" in pf or "10be" in pf or "p010" in pf or "12le" in pf:
        return (
            False,
            f"10-bit pixel format ('{pf}') is unsupported by HD 4000 VA-API; re-encode to 8-bit yuv420p H.264.",
        )
    if c and c not in SUPPORTED_HARDWARE_CODECS:
        return (
            False,
            f"Codec '{c}' lacks HD 4000 VA-API decode support; re-encoding to 8-bit H.264 MP4 is recommended.",
        )
    return True, "Compatible with Intel HD 4000 VA-API."


def probe_media(path: str | Path) -> MediaProbeResult:
    """Inspect a media file using ffprobe (with extension/image-header fallback)."""
    p = Path(path)
    kind = classify_media_extension(p)
    if kind == "image":
        w, h = 0, 0
        if p.exists():
            try:
                from PySide6.QtGui import QImageReader

                reader = QImageReader(str(p))
                sz = reader.size()
                if sz.isValid():
                    w, h = int(sz.width()), int(sz.height())
            except Exception:
                pass
        return MediaProbeResult(compatible=True, codec="image", width=w, height=h, reason="Static image cue")

    ffprobe_bin = shutil.which("ffprobe")
    if ffprobe_bin and p.exists():
        try:
            proc = subprocess.run(
                [
                    ffprobe_bin,
                    "-v",
                    "error",
                    "-show_entries",
                    "format=duration:stream=codec_type,codec_name,pix_fmt,width,height",
                    "-of",
                    "json",
                    str(p),
                ],
                capture_output=True,
                text=True,
                timeout=4.0,
                check=False,
                creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                info = json.loads(proc.stdout)
                streams = info.get("streams") or []
                fmt = info.get("format") or {}
                dur_s = float(fmt.get("duration") or 0.0)
                dur_ms = int(round(dur_s * 1000.0))

                if kind == "video":
                    v_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
                    if v_stream is None:
                        return MediaProbeResult(
                            compatible=False,
                            duration_ms=dur_ms,
                            reason="No video stream found in file.",
                        )
                    codec = str(v_stream.get("codec_name", ""))
                    pix_fmt = str(v_stream.get("pix_fmt", ""))
                    w = int(v_stream.get("width") or 0)
                    h = int(v_stream.get("height") or 0)
                    ok, reason = evaluate_video_compatibility(codec, pix_fmt, p.suffix)
                    return MediaProbeResult(
                        compatible=ok,
                        codec=codec,
                        pix_fmt=pix_fmt,
                        width=w,
                        height=h,
                        duration_ms=dur_ms,
                        reason=reason,
                    )

                if kind == "audio":
                    a_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)
                    if a_stream is None:
                        return MediaProbeResult(compatible=False, reason="No audio stream found in file.")
                    return MediaProbeResult(
                        compatible=True,
                        codec=str(a_stream.get("codec_name", "")),
                        duration_ms=dur_ms,
                        reason="Compatible audio stream.",
                    )
        except (subprocess.SubprocessError, OSError, ValueError, json.JSONDecodeError):
            pass

    if kind == "video":
        ok, reason = evaluate_video_compatibility("", "", p.suffix)
        return MediaProbeResult(compatible=ok, codec=p.suffix.lstrip("."), reason=reason)
    return MediaProbeResult(compatible=True, reason="Extension accepted (ffprobe unavailable).")


def default_transcode_output_path(src_path: str | Path, project_root: str | Path | None = None) -> Path:
    """Compute a non-destructive output path (<stem>_h264.mp4) inside project transcoded/ or beside source."""
    src = Path(src_path)
    out_dir = (Path(project_root) / "transcoded") if project_root else src.parent
    return out_dir / f"{src.stem}_h264.mp4"


RESOLUTION_PRESETS: dict[str, tuple[int, int] | None] = {
    "Keep Original": None,
    "1920 x 1080 (1080p Full HD)": (1920, 1080),
    "1280 x 720 (720p HD - Fast HD 4000)": (1280, 720),
    "1024 x 768 (4:3 XGA Projector)": (1024, 768),
    "854 x 480 (480p SD)": (854, 480),
}


_HW_ENCODER_CACHE: str | None = None
_HW_ENCODER_PROBED = False


def detect_preferred_h264_encoder() -> str:
    """Return the fastest working H.264 FFmpeg encoder on this machine (NVENC/QSV/AMF on Windows, else libx264)."""
    global _HW_ENCODER_CACHE, _HW_ENCODER_PROBED
    if _HW_ENCODER_PROBED:
        return _HW_ENCODER_CACHE or "libx264"
    _HW_ENCODER_PROBED = True
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin or sys.platform != "win32":
        _HW_ENCODER_CACHE = "libx264"
        return "libx264"
    for cand in ("h264_nvenc", "h264_qsv", "h264_amf"):
        try:
            proc = subprocess.run(
                [
                    ffmpeg_bin,
                    "-hide_banner",
                    "-v",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "color=black:s=256x256:d=0.05",
                    "-frames:v",
                    "1",
                    "-c:v",
                    cand,
                    "-f",
                    "null",
                    "-",
                ],
                capture_output=True,
                timeout=4.0,
                check=False,
                creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
            )
            if proc.returncode == 0:
                _HW_ENCODER_CACHE = cand
                return cand
        except (subprocess.SubprocessError, OSError):
            pass
    _HW_ENCODER_CACHE = "libx264"
    return "libx264"


def build_h264_transcode_command(
    src_path: str | Path,
    dst_path: str | Path,
    resolution: tuple[int, int] | None = None,
    crf: int = 18,
    deinterlace: bool = False,
) -> list[str]:
    """Return an FFmpeg command targeting 8-bit H.264 MP4 (using Windows GPU encoder when available)."""
    ffmpeg_bin = shutil.which("ffmpeg") or "ffmpeg"
    vf_filters: list[str] = []
    if deinterlace:
        vf_filters.append("yadif")
    if resolution is not None:
        w, h = max(16, int(resolution[0])), max(16, int(resolution[1]))
        vf_filters.append(
            f"scale={w}:{h}:force_original_aspect_ratio=decrease,pad=ceil(iw/2)*2:ceil(ih/2)*2"
        )
    else:
        # Ensure even dimensions required by yuv420p H.264 encoders
        vf_filters.append("pad=ceil(iw/2)*2:ceil(ih/2)*2")

    enc = detect_preferred_h264_encoder()
    q_val = str(max(10, min(32, int(crf))))
    if enc == "h264_nvenc":
        video_args = ["-c:v", "h264_nvenc", "-preset", "p4", "-rc", "vbr", "-cq", q_val, "-pix_fmt", "yuv420p"]
    elif enc == "h264_qsv":
        video_args = ["-c:v", "h264_qsv", "-global_quality", q_val, "-pix_fmt", "nv12"]
    elif enc == "h264_amf":
        video_args = ["-c:v", "h264_amf", "-rc", "cqp", "-qp_i", q_val, "-qp_p", q_val, "-pix_fmt", "yuv420p"]
    else:
        video_args = [
            "-c:v",
            "libx264",
            "-profile:v",
            "high",
            "-level:v",
            "4.1",
            "-pix_fmt",
            "yuv420p",
            "-preset",
            "fast",
            "-crf",
            q_val,
        ]

    cmd = [
        ffmpeg_bin,
        "-y",
        "-i",
        str(src_path),
        "-vf",
        ",".join(vf_filters),
        *video_args,
        "-movflags",
        "+faststart",
        "-c:a",
        "aac",
        "-b:a",
        "192k",
        str(dst_path),
    ]
    return cmd


def transcode_to_h264(
    src_path: str | Path,
    dst_path: str | Path | None = None,
    project_root: str | Path | None = None,
    resolution: tuple[int, int] | None = None,
    crf: int = 18,
    deinterlace: bool = False,
) -> tuple[bool, Path | None, str]:
    """Synchronously re-encode an incompatible video into 8-bit H.264 MP4."""
    src = Path(src_path)
    if not src.exists():
        return False, None, f"Source file does not exist: {src}"
    if shutil.which("ffmpeg") is None:
        return False, None, "ffmpeg is not installed on PATH."

    if dst_path:
        target = Path(dst_path)
    else:
        suffix = f"_{resolution[0]}x{resolution[1]}_h264.mp4" if resolution else "_h264.mp4"
        out_dir = (Path(project_root) / "transcoded") if project_root else src.parent
        target = out_dir / f"{src.stem}{suffix}"

    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.tmp.mp4")

    cmd = build_h264_transcode_command(src, tmp, resolution=resolution, crf=crf, deinterlace=deinterlace)
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=600,
            check=False,
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        )
        if proc.returncode != 0 or not tmp.exists():
            if tmp.exists():
                tmp.unlink()
            err = (proc.stderr or "FFmpeg re-encode failed").strip().splitlines()[-1:]
            return False, None, err[0] if err else "FFmpeg re-encode failed"
        tmp.replace(target)
        return True, target, f"Re-encoded to {target.name}"
    except (subprocess.SubprocessError, OSError) as exc:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
        return False, None, str(exc)


def transcode_to_h264_async(
    src_path: str | Path,
    on_done: Callable[[bool, Path | None, str], None],
    dst_path: str | Path | None = None,
    project_root: str | Path | None = None,
    resolution: tuple[int, int] | None = None,
    crf: int = 18,
    deinterlace: bool = False,
) -> threading.Thread:
    """Run H.264 transcode on a background thread and invoke on_done(ok, out_path, msg)."""

    def _job() -> None:
        ok, out_path, msg = transcode_to_h264(
            src_path,
            dst_path=dst_path,
            project_root=project_root,
            resolution=resolution,
            crf=crf,
            deinterlace=deinterlace,
        )
        on_done(ok, out_path, msg)

    t = threading.Thread(target=_job, name="ShowCue-TranscodeWorker", daemon=True)
    t.start()
    return t


def exceeds_1080p(width: int, height: int) -> bool:
    """Return True when media dimensions exceed 1920x1080 (landscape or portrait)."""
    w, h = int(width or 0), int(height or 0)
    return max(w, h) > 1920 or min(w, h) > 1080


def resize_image_file(
    src_path: str | Path,
    dst_path: str | Path | None = None,
    project_root: str | Path | None = None,
    max_size: tuple[int, int] = (1920, 1080),
) -> tuple[bool, Path | None, str]:
    """Resize an oversized image preserving aspect ratio and alpha into transcoded/."""
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QImage

    src = Path(src_path)
    if not src.exists():
        return False, None, f"Source image does not exist: {src}"
    img = QImage(str(src))
    if img.isNull():
        return False, None, f"Failed to decode image: {src}"

    mw, mh = max(16, int(max_size[0])), max(16, int(max_size[1]))
    scaled = img.scaled(mw, mh, Qt.KeepAspectRatio, Qt.SmoothTransformation)
    ext = src.suffix.lower()
    if ext not in (".png", ".jpg", ".jpeg", ".webp", ".bmp"):
        ext = ".png"
    if dst_path is not None:
        out = Path(dst_path)
    else:
        out_dir = (Path(project_root) / "transcoded") if project_root else src.parent
        out = out_dir / f"{src.stem}_{mw}x{mh}{ext}"
    out.parent.mkdir(parents=True, exist_ok=True)
    if not scaled.save(str(out)):
        return False, None, f"Failed to save resized image: {out}"
    return True, out, f"Resized image to {scaled.width()}x{scaled.height()}"
