"""OpenGL multi-point video projection mapping, 3x3 homography, VA-API/decodebin decoder, Vignette, and Test Card."""

from __future__ import annotations

from dataclasses import dataclass, field
from functools import lru_cache
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time
from typing import Any, Callable

import numpy as np
from PySide6.QtCore import QPointF, QRectF, QTimer, Qt, Signal
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetricsF,
    QGuiApplication,
    QImage,
    QPainter,
    QPainterPath,
    QPen,
    QPolygonF,
    QTransform,
)
from PySide6.QtOpenGLWidgets import QOpenGLWidget
from PySide6.QtWidgets import QWidget

from core.artnet import smoothstep
from core.show_model import (
    FadeCurve,
    ImageCue,
    ProjectionSurface,
    Show,
    TextCue,
    VideoCue,
    default_vignette,
    resolve_media_path,
)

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

QT_VIDEO_AVAILABLE = False
QMediaPlayer = None  # type: ignore
QVideoSink = None  # type: ignore
QUrl = None  # type: ignore
QObject = object  # type: ignore
if not GST_AVAILABLE:
    try:
        from PySide6.QtCore import QObject, QUrl  # type: ignore
        from PySide6.QtMultimedia import QMediaPlayer, QVideoSink  # type: ignore

        QT_VIDEO_AVAILABLE = True
    except ImportError:
        QT_VIDEO_AVAILABLE = False

_LIVE_QT_VIDEOS: set[Any] = set()


class _QtVideoDecoderWrapper(QObject):
    """Native Qt Multimedia (QMediaPlayer + QVideoSink) frame decoder fallback when GStreamer is unavailable."""

    def __init__(self, resolved_path: Path, start_ms: float = 0.0, rate: float = 1.0) -> None:
        super().__init__()
        self._disposed = False
        self._warmup_frames = 0
        self._pending_seek_ms: int | None = int(round(start_ms)) if start_ms > 0 else None
        self._latest_image: QImage | None = None
        self.sink = QVideoSink(self)
        self.player = QMediaPlayer(self)
        self.player.setVideoSink(self.sink)
        self.sink.videoFrameChanged.connect(self._on_frame)
        self.player.mediaStatusChanged.connect(self._on_media_status_changed)
        self.player.setSource(QUrl.fromLocalFile(str(resolved_path)))
        r = max(0.1, min(4.0, float(rate or 1.0)))
        if abs(r - 1.0) > 1e-3:
            self.player.setPlaybackRate(r)
        _LIVE_QT_VIDEOS.add(self)

    def _is_ready(self) -> bool:
        return self.player.mediaStatus() in (
            QMediaPlayer.MediaStatus.LoadedMedia,
            QMediaPlayer.MediaStatus.BufferedMedia,
            QMediaPlayer.MediaStatus.EndOfMedia,
        )

    def _on_media_status_changed(self, status: Any) -> None:
        if self._disposed:
            return
        if status in (
            QMediaPlayer.MediaStatus.LoadedMedia,
            QMediaPlayer.MediaStatus.BufferedMedia,
        ) and self._pending_seek_ms is not None:
            target = self._pending_seek_ms
            self._pending_seek_ms = None
            self.player.setPosition(target)

    def _on_frame(self, frame: Any) -> None:
        if self._disposed or frame is None or not frame.isValid():
            return
        # Skip the first 1-2 decoder warmup frames which can appear green before YUV chroma planes initialize.
        if self._warmup_frames < 2:
            self._warmup_frames += 1
            return
        img = frame.toImage()
        if not img.isNull():
            if img.format() not in (QImage.Format.Format_ARGB32, QImage.Format.Format_RGB32, QImage.Format.Format_RGBA8888):
                img = img.convertToFormat(QImage.Format.Format_ARGB32)
            self._latest_image = img

    def load_and_play(self, resolved_path: Path, start_ms: float = 0.0, rate: float = 1.0) -> None:
        """Reuse this QMediaPlayer/QVideoSink for the same or new file to avoid Qt6 FFmpeg teardown crashes."""
        self._disposed = False
        self._warmup_frames = 0
        self._latest_image = None
        target_url = QUrl.fromLocalFile(str(resolved_path))
        same_source = self.player.source() == target_url
        r = max(0.1, min(4.0, float(rate or 1.0)))
        if abs(self.player.playbackRate() - r) > 1e-3:
            self.player.setPlaybackRate(r)
        if not same_source:
            self.player.stop()
            self._pending_seek_ms = int(round(start_ms)) if start_ms > 0 else None
            self.player.setSource(target_url)
        else:
            self.seek_ms(start_ms, rate=r)
        self.player.play()

    def take_latest_frame(self) -> QImage | None:
        img = self._latest_image
        self._latest_image = None
        return img

    def play(self) -> None:
        if self._disposed:
            return
        if self._pending_seek_ms is not None and self._is_ready():
            target = self._pending_seek_ms
            self._pending_seek_ms = None
            self.player.setPosition(target)
        self.player.play()

    def pause(self) -> None:
        if not self._disposed:
            self.player.pause()

    def seek_ms(self, pos_ms: float, rate: float = 1.0) -> None:
        if self._disposed:
            return
        r = max(0.1, min(4.0, float(rate or 1.0)))
        if abs(self.player.playbackRate() - r) > 1e-3:
            self.player.setPlaybackRate(r)
        target = max(0, int(round(pos_ms)))
        if self._is_ready():
            self._pending_seek_ms = None
            self.player.setPosition(target)
        else:
            self._pending_seek_ms = target

    def is_end_of_media(self) -> bool:
        if self._disposed:
            return False
        return self.player.mediaStatus() == QMediaPlayer.MediaStatus.EndOfMedia

    def dispose(self) -> None:
        if self._disposed:
            return
        self._disposed = True
        try:
            self.sink.videoFrameChanged.disconnect(self._on_frame)
        except Exception:
            pass
        try:
            self.player.mediaStatusChanged.disconnect(self._on_media_status_changed)
        except Exception:
            pass
        try:
            self.player.stop()
        except Exception:
            pass
        def _cleanup() -> None:
            _LIVE_QT_VIDEOS.discard(self)
            self.deleteLater()
        QTimer.singleShot(250, _cleanup)

try:
    from OpenGL import GL  # type: ignore

    OPENGL_AVAILABLE = True
except ImportError:
    GL = None  # type: ignore
    OPENGL_AVAILABLE = False


VIGNETTE_STYLES = ("linear_sides", "rounded_rect", "soft_oval")
BLEND_MODES = ("normal", "screen", "additive", "multiply")


def sample_bilinear(
    control_points: list[list[dict[str, float]]],
    u_ratio: float,
    v_ratio: float,
) -> dict[str, float]:
    """Bilinearly interpolate {x, y, u, v} across an existing N x M control point grid."""
    rows = len(control_points)
    cols = len(control_points[0]) if rows else 0
    if rows == 0 or cols == 0:
        return {"x": u_ratio, "y": v_ratio, "u": u_ratio, "v": v_ratio}

    r_pos = max(0.0, min(rows - 1.0, v_ratio * (rows - 1)))
    c_pos = max(0.0, min(cols - 1.0, u_ratio * (cols - 1)))
    r0 = int(r_pos)
    c0 = int(c_pos)
    r1 = min(rows - 1, r0 + 1)
    c1 = min(cols - 1, c0 + 1)
    dr = r_pos - r0
    dc = c_pos - c0

    p00 = control_points[r0][c0]
    p01 = control_points[r0][c1]
    p10 = control_points[r1][c0]
    p11 = control_points[r1][c1]

    out: dict[str, float] = {}
    for key in ("x", "y", "u", "v"):
        top = p00[key] * (1.0 - dc) + p01[key] * dc
        bot = p10[key] * (1.0 - dc) + p11[key] * dc
        out[key] = float(top * (1.0 - dr) + bot * dr)
    return out


def subdivide_grid_axis(
    control_points: list[list[dict[str, float]]],
    new_rows: int,
    new_cols: int,
) -> list[list[dict[str, float]]]:
    """Subdivide an N x M control mesh while preserving existing warping."""
    new_rows = max(2, int(new_rows))
    new_cols = max(2, int(new_cols))
    new_grid: list[list[dict[str, float]]] = []
    for r in range(new_rows):
        v_ratio = r / (new_rows - 1)
        row: list[dict[str, float]] = []
        for c in range(new_cols):
            u_ratio = c / (new_cols - 1)
            row.append(sample_bilinear(control_points, u_ratio, v_ratio))
        new_grid.append(row)
    return new_grid


def compute_homography_matrix(
    src_quad: list[tuple[float, float]],
    dst_quad: list[tuple[float, float]],
) -> np.ndarray:
    """Solve 3x3 projective homography mapping src_quad (u,v) -> dst_quad (x,y)."""
    a_rows: list[list[float]] = []
    b_vals: list[float] = []
    for (u, v), (x, y) in zip(src_quad, dst_quad):
        a_rows.append([u, v, 1.0, 0.0, 0.0, 0.0, -x * u, -x * v])
        b_vals.append(x)
        a_rows.append([0.0, 0.0, 0.0, u, v, 1.0, -y * u, -y * v])
        b_vals.append(y)
    A = np.array(a_rows, dtype=np.float64)
    b = np.array(b_vals, dtype=np.float64)
    h_vec = np.linalg.solve(A, b)
    return np.array(
        [
            [h_vec[0], h_vec[1], h_vec[2]],
            [h_vec[3], h_vec[4], h_vec[5]],
            [h_vec[6], h_vec[7], 1.0],
        ],
        dtype=np.float64,
    )


def project_point(H: np.ndarray, u: float, v: float) -> tuple[float, float, float]:
    """Transform (u, v) by 3x3 homography H, returning (x, y, q) with projective w=q."""
    vec = H @ np.array([u, v, 1.0], dtype=np.float64)
    q = float(vec[2]) if abs(vec[2]) > 1e-8 else 1e-8
    return float(vec[0] / q), float(vec[1] / q), q


def build_mesh_geometry(surface: ProjectionSurface) -> tuple[np.ndarray, np.ndarray]:
    """Build interleaved float32 (x_ndc, y_ndc, u, v, q) vertices and uint32 triangle indices."""
    grid = surface.control_points
    rows = len(grid)
    cols = len(grid[0]) if rows else 0
    if rows < 2 or cols < 2:
        return np.zeros((0, 5), dtype=np.float32), np.zeros(0, dtype=np.uint32)

    homography: np.ndarray | None = None
    if rows == 2 and cols == 2:
        src = [(0.0, 0.0), (1.0, 0.0), (0.0, 1.0), (1.0, 1.0)]
        dst = [
            (grid[0][0]["x"], grid[0][0]["y"]),
            (grid[0][1]["x"], grid[0][1]["y"]),
            (grid[1][0]["x"], grid[1][0]["y"]),
            (grid[1][1]["x"], grid[1][1]["y"]),
        ]
        try:
            homography = compute_homography_matrix(src, dst)
        except np.linalg.LinAlgError:
            homography = None

    verts: list[list[float]] = []
    for r in range(rows):
        for c in range(cols):
            pt = grid[r][c]
            x_ndc = pt["x"] * 2.0 - 1.0
            y_ndc = 1.0 - pt["y"] * 2.0
            q = 1.0
            if homography is not None:
                px, py, q = project_point(homography, pt["u"], pt["v"])
                x_ndc = px * 2.0 - 1.0
                y_ndc = 1.0 - py * 2.0
            verts.append([x_ndc, y_ndc, pt["u"] * q, pt["v"] * q, q])

    indices: list[int] = []
    for r in range(rows - 1):
        for c in range(cols - 1):
            i0 = r * cols + c
            i1 = i0 + 1
            i2 = (r + 1) * cols + c
            i3 = i2 + 1
            indices.extend([i0, i2, i1, i1, i2, i3])

    return np.array(verts, dtype=np.float32), np.array(indices, dtype=np.uint32)


def interpolate_opacity(
    opacity_points: list[dict[str, Any]],
    pos_ms: float,
    base_opacity: float = 1.0,
) -> float:
    """Evaluate keyframed opacity [0.0..1.0] along opacity_points."""
    if not opacity_points:
        return max(0.0, min(1.0, base_opacity))
    pts = sorted(opacity_points, key=lambda p: float(p.get("time_ms", 0)))
    if pos_ms <= float(pts[0].get("time_ms", 0)):
        return max(0.0, min(1.0, float(pts[0].get("opacity", base_opacity)) * base_opacity))
    if pos_ms >= float(pts[-1].get("time_ms", 0)):
        return max(0.0, min(1.0, float(pts[-1].get("opacity", base_opacity)) * base_opacity))

    for i in range(len(pts) - 1):
        t0 = float(pts[i].get("time_ms", 0))
        t1 = float(pts[i + 1].get("time_ms", 0))
        if t0 <= pos_ms <= t1:
            o0 = float(pts[i].get("opacity", 1.0))
            o1 = float(pts[i + 1].get("opacity", 1.0))
            p = 1.0 if t1 <= t0 else (pos_ms - t0) / (t1 - t0)
            if pts[i + 1].get("curve") == FadeCurve.S_CURVE.value:
                p = smoothstep(p)
            return max(0.0, min(1.0, (o0 + (o1 - o0) * p) * base_opacity))
    return max(0.0, min(1.0, base_opacity))


def _text_cue_signature(cue: TextCue, show_name: str) -> str:
    payload = (
        f"{cue.text_content}|{cue.font_family}|{cue.font_size_pt}|{cue.font_bold}|"
        f"{cue.font_italic}|{cue.text_color}|{cue.bg_color}|{cue.outline_color}|"
        f"{cue.outline_width_px}|{cue.alignment}|{cue.padding_px}|{cue.number}|{show_name}"
    )
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()


def rasterize_text_cue(
    cue: TextCue,
    show_name: str = "ShowCue",
    width: int = 1280,
    height: int = 720,
) -> QImage:
    """Render live anti-aliased multi-line TextCue typography onto an RGBA QImage."""
    img = QImage(width, height, QImage.Format_RGBA8888)
    bg = QColor(cue.bg_color or "#00000000")
    img.fill(bg)

    rendered_text = (
        cue.text_content.replace("{show_name}", show_name)
        .replace("{cue_number}", cue.number or "")
    )
    lines = rendered_text.splitlines() or [""]

    painter = QPainter(img)
    painter.setRenderHint(QPainter.Antialiasing)
    painter.setRenderHint(QPainter.TextAntialiasing)

    default_font = "Helvetica Neue" if sys.platform == "darwin" else "DejaVu Sans"
    font = QFont(cue.font_family or default_font, max(8, int(cue.font_size_pt)))
    font.setBold(bool(cue.font_bold))
    font.setItalic(bool(cue.font_italic))
    painter.setFont(font)

    fm = QFontMetricsF(font)
    line_h = fm.lineSpacing()
    total_h = line_h * len(lines)
    pad = max(0, int(cue.padding_px))
    start_y = max(float(pad) + fm.ascent(), (height - total_h) / 2.0 + fm.ascent())

    fill_color = QColor(cue.text_color or "#FFFFFFFF")
    outline_color = QColor(cue.outline_color) if cue.outline_color else None
    outline_w = max(0, int(cue.outline_width_px))

    for i, line in enumerate(lines):
        line_w = fm.horizontalAdvance(line)
        if cue.alignment == "left":
            x = float(pad)
        elif cue.alignment == "right":
            x = max(float(pad), width - pad - line_w)
        else:
            x = (width - line_w) / 2.0
        y = start_y + i * line_h

        path = QPainterPath()
        path.addText(x, y, font, line)
        if outline_color and outline_w > 0:
            painter.setPen(QPen(outline_color, outline_w * 2, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
            painter.setBrush(Qt.NoBrush)
            painter.drawPath(path)
        painter.setPen(Qt.NoPen)
        painter.setBrush(fill_color)
        painter.drawPath(path)

    painter.end()
    return img


def generate_test_pattern_image(
    surface_name: str = "Main Surface",
    display_index: int = 1,
    width: int = 1280,
    height: int = 720,
) -> QImage:
    """Generate a high-precision theatrical projector alignment & color-bar test image."""
    img = QImage(width, height, QImage.Format_RGBA8888)
    img.fill(QColor("#111513"))

    p = QPainter(img)
    p.setRenderHint(QPainter.Antialiasing)

    # 16x9 alignment grid
    cols, rows = 16, 9
    p.setPen(QPen(QColor("#26352B"), 1))
    for c in range(cols + 1):
        x = int((c / cols) * (width - 1))
        p.drawLine(x, 0, x, height)
    for r in range(rows + 1):
        y = int((r / rows) * (height - 1))
        p.drawLine(0, y, width, y)

    # Outer border + diagonals for keystone verification
    p.setPen(QPen(QColor("#50C878"), 4))
    p.drawRect(2, 2, width - 4, height - 4)
    p.setPen(QPen(QColor("#2E7D4B"), 2))
    p.drawLine(0, 0, width, height)
    p.drawLine(width, 0, 0, height)

    # Corner registration reticles
    p.setPen(QPen(QColor("#FF3B30"), 3))
    for cx, cy in ((36, 36), (width - 36, 36), (36, height - 36), (width - 36, height - 36)):
        p.drawEllipse(QPointF(cx, cy), 18, 18)
        p.drawLine(cx - 24, cy, cx + 24, cy)
        p.drawLine(cx, cy - 24, cx, cy + 24)

    # Center geometry circle & crosshair (detects aspect distortion immediately)
    radius = min(width, height) * 0.28
    center = QPointF(width / 2.0, height / 2.0)
    p.setPen(QPen(QColor("#E6ECE8"), 3))
    p.drawEllipse(center, radius, radius)
    p.drawLine(int(center.x() - radius - 20), int(center.y()), int(center.x() + radius + 20), int(center.y()))
    p.drawLine(int(center.x()), int(center.y() - radius - 20), int(center.x()), int(center.y() + radius + 20))

    # SMPTE-style color bar strip near bottom
    bar_colors = ["#FFFFFF", "#FFE600", "#00E5FF", "#00E676", "#FF00E5", "#FF1744", "#2979FF"]
    bar_w = (width * 0.56) / len(bar_colors)
    bar_x0 = width * 0.22
    bar_y0 = height * 0.78
    bar_h = height * 0.11
    for idx, hex_c in enumerate(bar_colors):
        p.fillRect(QRectF(bar_x0 + idx * bar_w, bar_y0, bar_w + 1, bar_h), QColor(hex_c))

    # Center surface badge
    badge = QRectF(width * 0.28, height * 0.43, width * 0.44, height * 0.14)
    p.fillRect(badge, QColor(0, 0, 0, 200))
    p.setPen(QPen(QColor("#50C878"), 2))
    p.drawRect(badge)
    p.setFont(QFont("Helvetica Neue" if sys.platform == "darwin" else "DejaVu Sans", 22, QFont.Bold))
    p.setPen(QColor("#E6ECE8"))
    p.drawText(badge, Qt.AlignCenter, f"{surface_name}\n{width}x{height}  |  Display {display_index}")

    p.end()
    return img


def render_vignette_mask(
    vignette: dict[str, Any],
    width: int = 256,
    height: int = 144,
) -> QImage:
    """Build a vectorized black RGBA vignette overlay mask from surface vignette settings."""
    cfg = dict(default_vignette())
    if vignette:
        cfg.update(vignette)

    style = str(cfg.get("style", "linear_sides"))
    size = max(0.05, min(1.0, float(cfg.get("size", 0.82))))
    w_scale = max(0.15, min(1.0, float(cfg.get("width_scale", 1.0))))
    h_scale = max(0.15, min(1.0, float(cfg.get("height_scale", 1.0))))
    depth = max(0.0, min(1.0, float(cfg.get("depth", 0.85))))
    softness = max(0.01, min(1.0, float(cfg.get("softness", 0.35))))
    sides = cfg.get("sides") or {}
    s_left = max(0.0, min(0.5, float(sides.get("left", 0.15))))
    s_right = max(0.0, min(0.5, float(sides.get("right", 0.15))))
    s_top = max(0.0, min(0.5, float(sides.get("top", 0.15))))
    s_bot = max(0.0, min(0.5, float(sides.get("bottom", 0.15))))

    xs = np.linspace(0.0, 1.0, width, dtype=np.float32)[None, :]
    ys = np.linspace(0.0, 1.0, height, dtype=np.float32)[:, None]

    cx = 0.5
    cy = 0.5
    rx = max(0.05, 0.5 * size * w_scale)
    ry = max(0.05, 0.5 * size * h_scale)

    dx = np.abs(xs - cx) / rx
    dy = np.abs(ys - cy) / ry

    if style == "rounded_rect":
        # Rounded rectangle SDF normalized around 1.0 boundary
        edge_dist = np.maximum(dx, dy)
        corner_dist = np.sqrt(np.maximum(0.0, dx - 0.7) ** 2 + np.maximum(0.0, dy - 0.7) ** 2) + 0.7
        d = np.where((dx > 0.7) & (dy > 0.7), corner_dist, edge_dist)
        t = np.clip((d - (1.0 - softness)) / max(0.01, softness), 0.0, 1.0)
        alpha = t * t * (3.0 - 2.0 * t)
    elif style == "linear_sides":
        al = np.clip((s_left * w_scale - xs) / max(0.02, softness * 0.5), 0.0, 1.0) if s_left > 0 else 0.0
        ar = np.clip((xs - (1.0 - s_right * w_scale)) / max(0.02, softness * 0.5), 0.0, 1.0) if s_right > 0 else 0.0
        at = np.clip((s_top * h_scale - ys) / max(0.02, softness * 0.5), 0.0, 1.0) if s_top > 0 else 0.0
        ab = np.clip((ys - (1.0 - s_bot * h_scale)) / max(0.02, softness * 0.5), 0.0, 1.0) if s_bot > 0 else 0.0
        alpha = 1.0 - (1.0 - al) * (1.0 - ar) * (1.0 - at) * (1.0 - ab)
        # Also apply overall size aperture if shrunk below 1.0
        if size < 0.99:
            d = np.maximum(dx, dy)
            t = np.clip((d - (1.0 - softness)) / max(0.01, softness), 0.0, 1.0)
            alpha = np.maximum(alpha, t * t * (3.0 - 2.0 * t))
    elif style == "soft_oval":
        d = np.sqrt(dx * dx + dy * dy)
        t = np.clip((d - (1.0 - softness * 1.25)) / max(0.02, softness * 1.25), 0.0, 1.0)
        alpha = np.power(t, 1.5)
    else:  # radial_ellipse
        d = np.sqrt(dx * dx + dy * dy)
        t = np.clip((d - (1.0 - softness)) / max(0.01, softness), 0.0, 1.0)
        alpha = t * t * (3.0 - 2.0 * t)

    # Add per-side border bias for non-linear styles as well
    if style != "linear_sides":
        side_edge = np.zeros((height, width), dtype=np.float32)
        if s_left > 0.01:
            side_edge = np.maximum(side_edge, np.clip((s_left - xs) / max(0.02, s_left), 0.0, 1.0))
        if s_right > 0.01:
            side_edge = np.maximum(side_edge, np.clip((xs - (1.0 - s_right)) / max(0.02, s_right), 0.0, 1.0))
        if s_top > 0.01:
            side_edge = np.maximum(side_edge, np.clip((s_top - ys) / max(0.02, s_top), 0.0, 1.0))
        if s_bot > 0.01:
            side_edge = np.maximum(side_edge, np.clip((ys - (1.0 - s_bot)) / max(0.02, s_bot), 0.0, 1.0))
        alpha = np.maximum(alpha, side_edge * 0.85)

    alpha_u8 = np.clip(alpha * depth * 255.0, 0.0, 255.0).astype(np.uint8)
    rgba = np.zeros((height, width, 4), dtype=np.uint8)
    rgba[:, :, 3] = alpha_u8
    return QImage(rgba.data, width, height, width * 4, QImage.Format_RGBA8888).copy()


def build_video_gst_pipeline(media_path: str | Path, deinterlace: bool = False) -> str:
    """Build VA-API-capable decodebin pipeline isolating video/x-raw pads into RGBA appsink."""
    escaped = str(media_path).replace('"', '\\"')
    deint = " ! deinterlace" if deinterlace else ""
    return (
        f'filesrc location="{escaped}" ! decodebin name=dec ! video/x-raw ! queue max-size-buffers=4 ! videoconvert{deint} '
        "! video/x-raw,format=RGBA ! appsink name=vsink emit-signals=false max-buffers=2 drop=true sync=true"
    )


def _create_video_gst_pipeline(media_path: Path, deinterlace: bool = False) -> tuple[Any, Any]:
    """Construct a Gst.Pipeline that safely links ONLY video/ pads and drops audio/ pads."""
    pipeline = Gst.Pipeline.new(None)
    src = Gst.ElementFactory.make("filesrc", None)
    src.set_property("location", str(media_path))
    dec = Gst.ElementFactory.make("decodebin", "dec")
    queue = Gst.ElementFactory.make("queue", None)
    queue.set_property("max-size-buffers", 4)
    vconv = Gst.ElementFactory.make("videoconvert", None)
    capsfilter = Gst.ElementFactory.make("capsfilter", None)
    capsfilter.set_property("caps", Gst.Caps.from_string("video/x-raw,format=RGBA"))
    vsink = Gst.ElementFactory.make("appsink", "vsink")
    vsink.set_property("emit-signals", False)
    vsink.set_property("max-buffers", 2)
    vsink.set_property("drop", True)
    vsink.set_property("sync", True)

    elements = [src, dec, queue, vconv]
    deint_el = None
    if deinterlace:
        deint_el = Gst.ElementFactory.make("deinterlace", None)
        if deint_el is not None:
            elements.append(deint_el)
    elements.extend([capsfilter, vsink])

    for el in elements:
        pipeline.add(el)

    src.link(dec)
    if deint_el is not None:
        queue.link(deint_el)
        deint_el.link(vconv)
    else:
        queue.link(vconv)
    vconv.link(capsfilter)
    capsfilter.link(vsink)

    def _on_pad_added(_decodebin, pad) -> None:
        caps = pad.get_current_caps() or pad.query_caps(None)
        if not caps or caps.get_size() == 0:
            return
        name = caps.get_structure(0).get_name()
        if name.startswith("video/"):
            sink_pad = queue.get_static_pad("sink")
            if sink_pad and not sink_pad.is_linked():
                pad.link(sink_pad)

    dec.connect("pad-added", _on_pad_added)
    return pipeline, vsink


def proxy_video_path(media_path: Path, project_root: Path | None = None) -> Path:
    """Return cache path for a tiny 144p low-bitrate all-intra preview proxy in .showcue_cache/."""
    src = Path(media_path).resolve()
    try:
        mtime_ns = src.stat().st_mtime_ns
    except OSError:
        mtime_ns = 0
    digest = hashlib.sha1(f"{src}:{mtime_ns}:144p".encode("utf-8")).hexdigest()[:10]
    root = Path(project_root).resolve() if project_root else src.parent
    return root / ".showcue_cache" / f"{src.stem}_{digest}_proxy.mp4"


_PROXY_JOBS: set[str] = set()


def ensure_preview_proxy_async(
    media_path: Path,
    project_root: Path | None = None,
    on_ready: Callable[[Path], None] | None = None,
) -> Path | None:
    """Return existing 144p keyframe-every-frame proxy, or build it asynchronously in background."""
    p_path = proxy_video_path(media_path, project_root)
    if p_path.exists():
        return p_path
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin or not media_path.exists():
        return None
    key = str(p_path)
    if key in _PROXY_JOBS:
        return None
    _PROXY_JOBS.add(key)

    def _worker() -> None:
        try:
            p_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = p_path.with_suffix(".tmp.mp4")
            proc = subprocess.run(
                [
                    ffmpeg_bin,
                    "-y",
                    "-v",
                    "error",
                    "-i",
                    str(media_path),
                    "-vf",
                    "scale=-2:144",
                    "-c:v",
                    "libx264",
                    "-preset",
                    "ultrafast",
                    "-crf",
                    "34",
                    "-b:v",
                    "120k",
                    "-maxrate",
                    "180k",
                    "-bufsize",
                    "240k",
                    "-g",
                    "1",
                    "-an",
                    str(tmp),
                ],
                capture_output=True,
                timeout=60.0,
                check=False,
                creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
            )
            if proc.returncode == 0 and tmp.exists():
                tmp.replace(p_path)
                if on_ready is not None:
                    on_ready(p_path)
            elif tmp.exists():
                tmp.unlink(missing_ok=True)
        except (subprocess.SubprocessError, OSError):
            pass
        finally:
            _PROXY_JOBS.discard(key)

    threading.Thread(target=_worker, daemon=True, name="ShowCueProxyGen").start()
    return None


def extract_video_thumbnail(media_path: Path, pos_sec: float = 0.2) -> QImage | None:
    """Decode a single preview frame via ffmpeg at pos_sec for instant preview & scrubbing."""
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin or not media_path.exists():
        return None
    sec_str = f"{max(0.0, float(pos_sec)):.3f}"
    try:
        proc = subprocess.run(
            [
                ffmpeg_bin,
                "-v",
                "error",
                "-ss",
                sec_str,
                "-i",
                str(media_path),
                "-frames:v",
                "1",
                "-f",
                "image2pipe",
                "-vcodec",
                "png",
                "-",
            ],
            capture_output=True,
            timeout=3.0,
            check=False,
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        )
        if proc.returncode == 0 and proc.stdout:
            img = QImage.fromData(proc.stdout, "PNG")
            if not img.isNull():
                return img.convertToFormat(QImage.Format_RGBA8888)
    except (subprocess.SubprocessError, OSError):
        pass
    return None


@dataclass
class _VideoFade:
    start_ns: int
    duration_ms: int
    curve: str
    start_opacity: float
    target_opacity: float
    stop_when_done: bool = False
    start_params: dict[str, float] = field(default_factory=dict)
    target_params: dict[str, Any] = field(default_factory=dict)


class _CueOverrideProxy:
    """Lightweight read-only view over a cue with live FadeCue transform/filter overrides."""

    def __init__(self, cue: Any, overrides: dict[str, Any]) -> None:
        self._cue = cue
        self._overrides = overrides

    def __getattr__(self, name: str) -> Any:
        if name == "color_fx":
            base_fx = dict(getattr(self._cue, "color_fx", None) or {})
            for k in ("bw", "sepia", "invert", "colorize", "colorize_color", "brightness", "contrast", "gamma", "gain"):
                if k in self._overrides:
                    base_fx[k] = self._overrides[k]
            return base_fx
        if name in self._overrides:
            return self._overrides[name]
        return getattr(self._cue, name)


@dataclass
class _ActiveVisualLayer:
    cue_id: str
    kind: str  # "video" | "image" | "text"
    surface_id: str
    blend_mode: str
    base_opacity: float
    current_opacity: float
    started_ns: int
    paused: bool = False
    paused_elapsed_ns: int = 0
    audition: bool = False
    image: QImage | None = None
    text_sig: str = ""
    cue_ref: Any = None
    pipeline: Any = None
    vsink: Any = None
    qt_video: Any = None
    active_fade: _VideoFade | None = None
    live_overrides: dict[str, Any] = field(default_factory=dict)
    opacity_locked: bool = False
    z_order: int = 0


class VideoStageManager:
    """Manages active VideoCue/ImageCue/TextCue layers, opacity fades, and stage output state."""

    def __init__(self, show: Show | None = None) -> None:
        self._show = show
        self._project_root: Path | None = None
        self._layers: dict[str, _ActiveVisualLayer] = {}
        self._lock = threading.RLock()
        self._stage_blackout = False
        self._test_pattern = False
        self._panic_active = False
        self._panic_start_ns = 0
        self._panic_duration_ms = 1500
        self._master_opacity = 1.0
        self._vignette_cache: dict[str, tuple[str, QImage]] = {}
        self._test_card_cache: dict[str, tuple[str, QImage]] = {}
        self._on_visual_idle: Callable[[], None] | None = None

    def set_on_visual_idle(self, cb: Callable[[], None] | None) -> None:
        self._on_visual_idle = cb

    def configure(self, show: Show, project_root: str | Path | None = None) -> None:
        with self._lock:
            self._show = show
            self._project_root = Path(project_root) if project_root else None

    @property
    def test_pattern(self) -> bool:
        return self._test_pattern

    def set_test_pattern(self, enabled: bool) -> None:
        with self._lock:
            self._test_pattern = bool(enabled)

    def set_stage_blackout(self, enabled: bool) -> None:
        with self._lock:
            self._stage_blackout = bool(enabled)

    def get_vignette_mask(self, surface: ProjectionSurface) -> QImage | None:
        v = surface.vignette or {}
        if not v.get("enabled"):
            return None
        sig = repr(sorted(v.items()))
        cached = self._vignette_cache.get(surface.id)
        if cached and cached[0] == sig:
            return cached[1]
        mask = render_vignette_mask(v)
        self._vignette_cache[surface.id] = (sig, mask)
        return mask

    def get_test_card(self, surface: ProjectionSurface) -> QImage:
        sig = f"{surface.name}|{surface.display_index}"
        cached = self._test_card_cache.get(surface.id)
        if cached and cached[0] == sig:
            return cached[1]
        card = generate_test_pattern_image(surface.name, surface.display_index)
        self._test_card_cache[surface.id] = (sig, card)
        return card

    def _begin_crossfade_on_surface(
        self,
        cue: VideoCue | ImageCue | TextCue,
        target_opacity: float,
        now_ns: int,
    ) -> tuple[float, _VideoFade | None]:
        """Configure fade-in for cue on top of any existing layers without killing them."""
        fade_ms = max(0, int(getattr(cue, "fade_in_ms", 0) or 0))
        if fade_ms <= 0:
            return target_opacity, None
        fade_in = _VideoFade(
            start_ns=now_ns,
            duration_ms=fade_ms,
            curve=FadeCurve.S_CURVE.value,
            start_opacity=0.0,
            target_opacity=max(0.0, min(1.0, float(target_opacity))),
            stop_when_done=False,
        )
        return 0.0, fade_in

    def update_live_cue(self, cue: VideoCue | ImageCue | TextCue) -> None:
        """Apply live Opacity, Blend Mode, Surface, or Transform edits onto a running stage layer."""
        with self._lock:
            layer = self._layers.get(cue.id)
            if layer is None:
                return
            layer.surface_id = cue.surface_id
            layer.blend_mode = cue.blend_mode
            layer.z_order = int(getattr(cue, "z_order", 0))
            layer.base_opacity = float(cue.opacity)
            if layer.active_fade is None:
                layer.current_opacity = float(cue.opacity)
            layer.cue_ref = cue

    def start_text_cue(self, cue: TextCue, audition: bool = False) -> None:
        show_name = self._show.show_name if self._show else "ShowCue"
        sig = _text_cue_signature(cue, show_name)
        now = time.monotonic_ns()
        with self._lock:
            self._panic_active = False
            self._master_opacity = 1.0
            existing = self._layers.get(cue.id)
            if existing and existing.text_sig == sig and existing.image is not None:
                img = existing.image
            else:
                img = rasterize_text_cue(cue, show_name=show_name)
            op = interpolate_opacity(cue.opacity_points, 0.0, cue.opacity)
            init_op, fade_in = self._begin_crossfade_on_surface(cue, op, now)
            self._layers[cue.id] = _ActiveVisualLayer(
                cue_id=cue.id,
                kind="text",
                surface_id=cue.surface_id,
                blend_mode=cue.blend_mode,
                base_opacity=cue.opacity,
                current_opacity=init_op,
                started_ns=now,
                audition=audition,
                image=img,
                text_sig=sig,
                cue_ref=cue,
                active_fade=fade_in,
                z_order=int(getattr(cue, "z_order", 0)),
            )

    def start_image_cue(self, cue: ImageCue, audition: bool = False) -> bool:
        resolved = resolve_media_path(cue.file_path, self._project_root)
        img: QImage | None = None
        if resolved and resolved.exists():
            loaded = QImage(str(resolved))
            if not loaded.isNull():
                img = loaded.convertToFormat(QImage.Format_RGBA8888)
        op = interpolate_opacity(cue.opacity_points, 0.0, cue.opacity)
        now = time.monotonic_ns()
        with self._lock:
            self._panic_active = False
            self._master_opacity = 1.0
            init_op, fade_in = self._begin_crossfade_on_surface(cue, op, now)
            self._layers[cue.id] = _ActiveVisualLayer(
                cue_id=cue.id,
                kind="image",
                surface_id=cue.surface_id,
                blend_mode=cue.blend_mode,
                base_opacity=cue.opacity,
                current_opacity=init_op,
                started_ns=now,
                audition=audition,
                image=img,
                cue_ref=cue,
                active_fade=fade_in,
                z_order=int(getattr(cue, "z_order", 0)),
            )
        return img is not None

    def start_video_cue(self, cue: VideoCue, audition: bool = False) -> bool:
        start_ms = max(0, int(getattr(cue, "start_time_ms", 0) or 0))
        rate = max(0.1, min(4.0, float(getattr(cue, "playback_rate", 1.0) or 1.0)))
        resolved = resolve_media_path(cue.file_path, self._project_root)
        thumb = (
            extract_video_thumbnail(resolved, pos_sec=start_ms / 1000.0)
            if (resolved and resolved.exists() and start_ms > 0)
            else (extract_video_thumbnail(resolved) if (resolved and resolved.exists()) else None)
        )
        prev_qt_video = None
        with self._lock:
            old_layer = self._layers.get(cue.id)
            if old_layer is not None and old_layer.qt_video is not None and not getattr(old_layer.qt_video, "_disposed", True):
                prev_qt_video = old_layer.qt_video
                old_layer.qt_video = None
        self.stop_cue(cue.id)

        pipeline = None
        vsink = None
        qt_video = None
        if GST_AVAILABLE and resolved and resolved.exists():
            try:
                pipeline, vsink = _create_video_gst_pipeline(resolved, deinterlace=cue.deinterlace)
                if start_ms > 0 or abs(rate - 1.0) > 1e-3:
                    pipeline.set_state(Gst.State.PAUSED)
                    pipeline.get_state(Gst.SECOND)
                    pipeline.seek(
                        rate,
                        Gst.Format.TIME,
                        Gst.SeekFlags.FLUSH | Gst.SeekFlags.ACCURATE,
                        Gst.SeekType.SET,
                        int(start_ms * 1_000_000),
                        Gst.SeekType.NONE,
                        0,
                    )
                pipeline.set_state(Gst.State.PLAYING)
            except Exception:
                pipeline = None
                vsink = None
        elif QT_VIDEO_AVAILABLE and resolved and resolved.exists():
            try:
                if prev_qt_video is not None:
                    qt_video = prev_qt_video
                    qt_video.load_and_play(resolved, start_ms=start_ms, rate=rate)
                else:
                    qt_video = _QtVideoDecoderWrapper(resolved, start_ms=start_ms, rate=rate)
                    qt_video.play()
            except Exception as exc:
                print(f"[VideoStageManager] QtMultimedia video error on cue {cue.id}: {exc}")
                qt_video = None

        now = time.monotonic_ns()
        with self._lock:
            self._panic_active = False
            self._master_opacity = 1.0
            init_op, fade_in = self._begin_crossfade_on_surface(cue, cue.opacity, now)
            self._layers[cue.id] = _ActiveVisualLayer(
                cue_id=cue.id,
                kind="video",
                surface_id=cue.surface_id,
                blend_mode=cue.blend_mode,
                base_opacity=cue.opacity,
                current_opacity=init_op,
                started_ns=now,
                audition=audition,
                image=thumb,
                cue_ref=cue,
                pipeline=pipeline,
                vsink=vsink,
                qt_video=qt_video,
                active_fade=fade_in,
                z_order=int(getattr(cue, "z_order", 0)),
            )
        return True

    def _pull_sample_to_qimage(self, sample: Any) -> QImage | None:
        if sample is None:
            return None
        buf = sample.get_buffer()
        caps = sample.get_caps()
        if not caps or caps.get_size() == 0:
            return None
        s = caps.get_structure(0)
        w = s.get_value("width")
        h = s.get_value("height")
        ok, map_info = buf.map(Gst.MapFlags.READ)
        if ok:
            try:
                return QImage(map_info.data, w, h, w * 4, QImage.Format_RGBA8888).copy()
            finally:
                buf.unmap(map_info)
        return None

    def pause_cue(self, cue_id: str) -> None:
        pipeline = None
        qt_video = None
        with self._lock:
            layer = self._layers.get(cue_id)
            if layer and not layer.paused:
                layer.paused = True
                layer.paused_elapsed_ns = max(0, time.monotonic_ns() - layer.started_ns)
                pipeline = layer.pipeline
                qt_video = layer.qt_video
        if pipeline is not None and GST_AVAILABLE:
            pipeline.set_state(Gst.State.PAUSED)
        elif qt_video is not None:
            qt_video.pause()

    def resume_cue(self, cue_id: str) -> None:
        pipeline = None
        qt_video = None
        with self._lock:
            layer = self._layers.get(cue_id)
            if layer and layer.paused:
                layer.started_ns = time.monotonic_ns() - layer.paused_elapsed_ns
                layer.paused = False
                pipeline = layer.pipeline
                qt_video = layer.qt_video
        if pipeline is not None and GST_AVAILABLE:
            pipeline.set_state(Gst.State.PLAYING)
        elif qt_video is not None:
            qt_video.play()

    def stop_cue(self, cue_id: str) -> None:
        with self._lock:
            layer = self._layers.pop(cue_id, None)
        # Teardown GStreamer outside self._lock to prevent streaming-thread deadlock/crash
        if layer and layer.pipeline is not None and GST_AVAILABLE:
            try:
                layer.pipeline.set_state(Gst.State.NULL)
            except Exception:
                pass
        if layer and layer.qt_video is not None:
            layer.qt_video.dispose()

    def seek_ms(self, cue_id: str, pos_ms: float, rate: float = 1.0) -> None:
        """Seek an active video layer to pos_ms (keeping video picture synced with trimmed/scrubbed audio)."""
        with self._lock:
            layer = self._layers.get(cue_id)
            pipeline = layer.pipeline if layer is not None else None
            qt_video = layer.qt_video if layer is not None else None
        if pipeline is not None and GST_AVAILABLE:
            try:
                r = max(0.1, min(4.0, float(rate or 1.0)))
                pipeline.seek(
                    r,
                    Gst.Format.TIME,
                    Gst.SeekFlags.FLUSH | Gst.SeekFlags.ACCURATE,
                    Gst.SeekType.SET,
                    int(max(0.0, float(pos_ms)) * 1_000_000),
                    Gst.SeekType.NONE,
                    0,
                )
            except Exception:
                pass
        elif qt_video is not None:
            qt_video.seek_ms(pos_ms, rate=rate)

    def start_fade(
        self,
        cue_id: str,
        target_opacity: float | None = None,
        duration_ms: int = 0,
        curve: str = FadeCurve.S_CURVE.value,
        stop_when_done: bool = False,
        target_params: dict[str, Any] | None = None,
    ) -> bool:
        with self._lock:
            layer = self._layers.get(cue_id)
            if not layer:
                return False
            params = dict(target_params or {})
            if "opacity" in params:
                dest_op = float(params["opacity"])
            elif target_opacity is not None:
                dest_op = float(target_opacity)
            else:
                dest_op = layer.current_opacity

            start_p: dict[str, float] = {}
            cue = layer.cue_ref
            base_fx = (getattr(cue, "color_fx", None) or {}) if cue is not None else {}
            for k, v in params.items():
                if k == "opacity" or not isinstance(v, (int, float)) or isinstance(v, bool):
                    continue
                if k in layer.live_overrides and isinstance(layer.live_overrides[k], (int, float)):
                    start_p[k] = float(layer.live_overrides[k])
                elif k in ("brightness", "contrast", "gamma", "gain"):
                    default_v = 0.0 if k == "brightness" else 1.0
                    start_p[k] = float(base_fx.get(k, default_v))
                elif cue is not None:
                    default_v = 1.0 if k in ("scale_x", "scale_y") else 0.0
                    start_p[k] = float(getattr(cue, k, default_v))

            dur_ms = max(0, int(duration_ms))
            dest_clamped = max(0.0, min(1.0, dest_op))
            if dur_ms <= 0 and not stop_when_done:
                layer.current_opacity = dest_clamped
                layer.base_opacity = dest_clamped
                layer.opacity_locked = True
                for k, tv in params.items():
                    if k != "opacity":
                        layer.live_overrides[k] = tv
                layer.active_fade = None
                return True

            layer.active_fade = _VideoFade(
                start_ns=time.monotonic_ns(),
                duration_ms=dur_ms,
                curve=curve,
                start_opacity=layer.current_opacity,
                target_opacity=dest_clamped,
                stop_when_done=stop_when_done,
                start_params=start_p,
                target_params=params,
            )
            return True

    def panic_fade(self, duration_ms: int = 1500) -> None:
        with self._lock:
            if duration_ms <= 0:
                self.hard_blackout()
                return
            now = time.monotonic_ns()
            for cid in list(self._layers.keys()):
                if cid.startswith("__panic_"):
                    continue
                layer = self._layers.pop(cid)
                layer.active_fade = _VideoFade(
                    start_ns=now,
                    duration_ms=int(duration_ms),
                    curve=FadeCurve.S_CURVE.value,
                    start_opacity=layer.current_opacity,
                    target_opacity=0.0,
                    stop_when_done=True,
                )
                self._layers[f"__panic_{now}_{cid}"] = layer

    def cancel_panic(self) -> int:
        """Restore layers that were fading out during panic_fade back to their pre-panic opacity."""
        restored = 0
        with self._lock:
            self._panic_active = False
            self._master_opacity = 1.0
            for k in [key for key in self._layers.keys() if key.startswith("__panic_")]:
                layer = self._layers.pop(k)
                if layer.active_fade is not None:
                    layer.current_opacity = layer.active_fade.start_opacity
                    layer.active_fade = None
                self._layers[layer.cue_id] = layer
                restored += 1
        return restored

    def hard_blackout(self) -> None:
        with self._lock:
            self._panic_active = False
            self._master_opacity = 0.0
            for cid in list(self._layers.keys()):
                self.stop_cue(cid)
        if self._on_visual_idle is not None:
            self._on_visual_idle()

    def tick(self, now_ns: int | None = None) -> None:
        now = time.monotonic_ns() if now_ns is None else now_ns
        video_poll_targets: list[tuple[str, Any, Any]] = []
        qt_video_targets: list[tuple[str, Any]] = []
        eos_cues: list[str] = []

        with self._lock:
            if self._panic_active:
                elapsed = (now - self._panic_start_ns) / 1_000_000.0
                if elapsed >= self._panic_duration_ms:
                    hard = True
                else:
                    hard = False
                    self._master_opacity = max(0.0, 1.0 - smoothstep(elapsed / max(1, self._panic_duration_ms)))
            else:
                hard = False

            for cid, layer in list(self._layers.items()):
                if layer.paused:
                    continue
                if layer.kind == "video" and layer.pipeline is not None and GST_AVAILABLE:
                    video_poll_targets.append((cid, layer.pipeline, layer.vsink))
                elif layer.kind == "video" and layer.qt_video is not None and QT_VIDEO_AVAILABLE:
                    qt_video_targets.append((cid, layer.qt_video))

                pos_ms = (now - layer.started_ns) / 1_000_000.0
                if layer.active_fade is not None:
                    f = layer.active_fade
                    p = 1.0 if f.duration_ms <= 0 else min(1.0, ((now - f.start_ns) / 1_000_000.0) / f.duration_ms)
                    eased = smoothstep(p) if f.curve == FadeCurve.S_CURVE.value else p
                    layer.current_opacity = f.start_opacity + (f.target_opacity - f.start_opacity) * eased
                    for k, tv in f.target_params.items():
                        if k == "opacity":
                            continue
                        if k in f.start_params and isinstance(tv, (int, float)) and not isinstance(tv, bool):
                            sv = f.start_params[k]
                            layer.live_overrides[k] = sv + (float(tv) - sv) * eased
                        elif p >= 1.0:
                            layer.live_overrides[k] = tv
                    if p >= 1.0:
                        layer.base_opacity = layer.current_opacity
                        layer.opacity_locked = True
                        layer.active_fade = None
                        if f.stop_when_done:
                            eos_cues.append(cid)
                            continue
                elif (
                    not layer.opacity_locked
                    and layer.kind in ("text", "image")
                    and isinstance(layer.cue_ref, (TextCue, ImageCue))
                ):
                    layer.current_opacity = interpolate_opacity(
                        layer.cue_ref.opacity_points, pos_ms, layer.base_opacity
                    )

        if hard:
            self.hard_blackout()
            return

        # Poll GStreamer frames and EOS/ERROR outside self._lock
        for cid, pipeline, vsink in video_poll_targets:
            if vsink is not None:
                sample = vsink.emit("try-pull-sample", 0)
                if sample is not None:
                    img = self._pull_sample_to_qimage(sample)
                    if img is not None:
                        with self._lock:
                            layer = self._layers.get(cid)
                            if layer:
                                layer.image = img
            bus = pipeline.get_bus()
            if bus is not None:
                msg = bus.pop_filtered(Gst.MessageType.EOS | Gst.MessageType.ERROR)
                if msg is not None:
                    if msg.type == Gst.MessageType.EOS:
                        eos_cues.append(cid)
                    elif msg.type == Gst.MessageType.ERROR:
                        err, dbg = msg.parse_error()
                        print(f"[VideoStageManager] GStreamer error on cue {cid}: {err} ({dbg})")
                        eos_cues.append(cid)

        # Poll Qt Multimedia decoded frames and EOS outside self._lock
        for cid, qv in qt_video_targets:
            img = qv.take_latest_frame()
            if img is not None:
                with self._lock:
                    layer = self._layers.get(cid)
                    if layer is not None:
                        layer.image = img
            if qv.is_end_of_media():
                eos_cues.append(cid)

        for cid in eos_cues:
            self.stop_cue(cid)
        if eos_cues and not self.snapshot_layers(include_audition=True) and self._on_visual_idle is not None:
            self._on_visual_idle()

    def snapshot_layers(self, include_audition: bool = False) -> list[_ActiveVisualLayer]:
        with self._lock:
            if self._stage_blackout and not include_audition:
                return []
            layers = [
                layer
                for layer in self._layers.values()
                if include_audition or not layer.audition
            ]
            layers.sort(key=lambda layer: layer.z_order)
            return layers

    def effective_opacity(self, layer: _ActiveVisualLayer) -> float:
        return max(0.0, min(1.0, layer.current_opacity * self._master_opacity))


def transform_layer_image(
    img: QImage,
    scale_x: float = 1.0,
    scale_y: float = 1.0,
    rotation_deg: float = 0.0,
    flip_h: bool = False,
    flip_v: bool = False,
    crop_top: float = 0.0,
    crop_bottom: float = 0.0,
    crop_left: float = 0.0,
    crop_right: float = 0.0,
    translate_x: float = 0.0,
    translate_y: float = 0.0,
    target_aspect: float | None = None,
) -> QImage:
    """Apply aspect-preserving canvas fit, crop (T/B/L/R), translation (X/Y), scale, rotate, and flip."""
    sx = max(0.05, min(5.0, float(scale_x))) * (-1.0 if flip_h else 1.0)
    sy = max(0.05, min(5.0, float(scale_y))) * (-1.0 if flip_v else 1.0)
    rot = float(rotation_deg)
    tx_n = max(-1.5, min(1.5, float(translate_x)))
    ty_n = max(-1.5, min(1.5, float(translate_y)))
    cl = max(0.0, min(0.48, float(crop_left)))
    cr = max(0.0, min(0.48, float(crop_right)))
    ct = max(0.0, min(0.48, float(crop_top)))
    cb = max(0.0, min(0.48, float(crop_bottom)))
    has_crop = (cl > 1e-4 or cr > 1e-4 or ct > 1e-4 or cb > 1e-4)
    has_trans = (abs(tx_n) > 1e-4 or abs(ty_n) > 1e-4)

    w, h = img.width(), img.height()
    if w <= 0 or h <= 0:
        return img
    img_aspect = w / float(h)
    need_aspect_pad = target_aspect is not None and abs(img_aspect - target_aspect) > 0.02

    if abs(sx - 1.0) < 1e-4 and abs(sy - 1.0) < 1e-4 and abs(rot) < 0.01 and not has_crop and not has_trans and not need_aspect_pad:
        return img

    if need_aspect_pad and target_aspect is not None:
        if img_aspect < target_aspect:
            ch = h
            cw = max(w, int(round(h * target_aspect)))
        else:
            cw = w
            ch = max(h, int(round(w / max(0.1, target_aspect))))
    else:
        cw, ch = w, h

    out = QImage(cw, ch, QImage.Format_RGBA8888)
    out.fill(QColor(0, 0, 0, 0))
    crop_w = max(0.0, (1.0 - cl - cr) * w)
    crop_h = max(0.0, (1.0 - ct - cb) * h)
    if crop_w < 1.0 or crop_h < 1.0:
        return out

    p = QPainter(out)
    p.setRenderHint(QPainter.Antialiasing)
    p.setRenderHint(QPainter.SmoothPixmapTransform)
    p.translate(cw / 2.0 + tx_n * cw, ch / 2.0 + ty_n * ch)
    p.rotate(rot)
    p.scale(sx, sy)
    p.translate(-w / 2.0, -h / 2.0)
    src_rect = QRectF(cl * w, ct * h, crop_w, crop_h)
    p.drawImage(src_rect, img, src_rect)
    p.end()
    return out


@lru_cache(maxsize=64)
def _build_color_lut(
    gain_q: int,
    bright_q: int,
    contrast_q: int,
    gamma_q: int,
    invert: bool,
) -> np.ndarray:
    """Build a 256-entry uint8 LUT combining Gain/Exposure, Brightness, Contrast, Gamma, and Invert."""
    x = np.arange(256, dtype=np.float32) / 255.0
    gain = max(0.0, min(5.0, gain_q / 100.0))
    bright = max(-1.0, min(1.0, bright_q / 100.0))
    contrast = max(0.0, min(5.0, contrast_q / 100.0))
    gamma = max(0.1, min(5.0, gamma_q / 100.0))

    x = x * gain + bright
    x = (x - 0.5) * contrast + 0.5
    x = np.clip(x, 0.0, 1.0)
    if abs(gamma - 1.0) > 1e-3:
        x = np.power(x, 1.0 / gamma)
    if invert:
        x = 1.0 - x
    return np.clip(x * 255.0, 0.0, 255.0).astype(np.uint8)


def apply_color_filters(img: QImage, fx: dict[str, Any] | None) -> QImage:
    """Apply fast LUT + NumPy color filters (B&W, Sepia, Colorize, Invert, Brightness, Contrast, Gamma, Gain)."""
    if not fx or img.isNull():
        return img
    bw_mix = max(0.0, min(1.0, float(fx.get("bw_blend", 1.0)))) if bool(fx.get("bw", False)) else 0.0
    sepia_mix = max(0.0, min(1.0, float(fx.get("sepia_blend", 1.0)))) if bool(fx.get("sepia", False)) else 0.0
    invert_mix = max(0.0, min(1.0, float(fx.get("invert_blend", 1.0)))) if bool(fx.get("invert", False)) else 0.0
    colorize_mix = max(0.0, min(1.0, float(fx.get("colorize_blend", 1.0)))) if bool(fx.get("colorize", False)) else 0.0
    brightness = float(fx.get("brightness", 0.0))
    contrast = float(fx.get("contrast", 1.0))
    gamma = float(fx.get("gamma", 1.0))
    gain = float(fx.get("gain", 1.0))

    if (
        bw_mix <= 1e-3
        and sepia_mix <= 1e-3
        and invert_mix <= 1e-3
        and colorize_mix <= 1e-3
        and abs(brightness) < 1e-3
        and abs(contrast - 1.0) < 1e-3
        and abs(gamma - 1.0) < 1e-3
        and abs(gain - 1.0) < 1e-3
    ):
        return img

    src = img if img.format() == QImage.Format_RGBA8888 else img.convertToFormat(QImage.Format_RGBA8888)
    w, h = src.width(), src.height()
    if w <= 0 or h <= 0:
        return img

    arr = np.frombuffer(src.bits(), dtype=np.uint8).reshape((h, src.bytesPerLine() // 4, 4))[:, :w, :]
    out = arr.copy()
    rgb = out[..., :3]

    # 1. Per-effect blended color mode transforms (B&W / Sepia / Colorize)
    if bw_mix > 1e-3 or sepia_mix > 1e-3 or colorize_mix > 1e-3:
        r = rgb[..., 0].astype(np.float32)
        g = rgb[..., 1].astype(np.float32)
        b = rgb[..., 2].astype(np.float32)
        if bw_mix > 1e-3:
            lum = 0.299 * r + 0.587 * g + 0.114 * b
            inv = 1.0 - bw_mix
            r = r * inv + lum * bw_mix
            g = g * inv + lum * bw_mix
            b = b * inv + lum * bw_mix
        if sepia_mix > 1e-3:
            sr = 0.393 * r + 0.769 * g + 0.189 * b
            sg = 0.349 * r + 0.686 * g + 0.168 * b
            sb = 0.272 * r + 0.534 * g + 0.131 * b
            inv = 1.0 - sepia_mix
            r = r * inv + sr * sepia_mix
            g = g * inv + sg * sepia_mix
            b = b * inv + sb * sepia_mix
        if colorize_mix > 1e-3:
            lum = 0.299 * r + 0.587 * g + 0.114 * b
            qc = QColor(str(fx.get("colorize_color") or "#FF9900"))
            cr = lum * (qc.red() / 255.0)
            cg = lum * (qc.green() / 255.0)
            cb = lum * (qc.blue() / 255.0)
            inv = 1.0 - colorize_mix
            r = r * inv + cr * colorize_mix
            g = g * inv + cg * colorize_mix
            b = b * inv + cb * colorize_mix
        rgb[..., 0] = np.clip(r, 0.0, 255.0).astype(np.uint8)
        rgb[..., 1] = np.clip(g, 0.0, 255.0).astype(np.uint8)
        rgb[..., 2] = np.clip(b, 0.0, 255.0).astype(np.uint8)

    # 2. Combined 256-entry LUT (Gain/Exposure, Brightness, Contrast, Gamma) + blended Invert
    gain_q = int(round(gain * 100.0))
    bright_q = int(round(brightness * 100.0))
    contrast_q = int(round(contrast * 100.0))
    gamma_q = int(round(gamma * 100.0))
    if gain_q != 100 or bright_q != 0 or contrast_q != 100 or gamma_q != 100:
        lut = _build_color_lut(gain_q, bright_q, contrast_q, gamma_q, False)
        out[..., :3] = lut[rgb]

    if invert_mix > 1e-3:
        if invert_mix >= 1.0 - 1e-3:
            out[..., :3] = 255 - out[..., :3]
        else:
            f = out[..., :3].astype(np.float32)
            out[..., :3] = np.clip(f * (1.0 - invert_mix) + (255.0 - f) * invert_mix, 0.0, 255.0).astype(np.uint8)

    return QImage(out.data, w, h, w * 4, QImage.Format_RGBA8888).copy()


def apply_chained_layer_transform(
    img: QImage,
    cue: Any,
    global_xform: dict[str, Any] | None = None,
    global_color_fx: dict[str, Any] | None = None,
    target_aspect: float | None = None,
) -> QImage:
    """Apply Global Filters + Transform (unless bypassed) followed by per-cue Filters + Transform."""
    cur = img
    bypass = bool(getattr(cue, "bypass_global", False))
    if not bypass:
        if global_color_fx:
            cur = apply_color_filters(cur, global_color_fx)
        if global_xform:
            cur = transform_layer_image(
                cur,
                scale_x=float(global_xform.get("scale_x", 1.0)),
                scale_y=float(global_xform.get("scale_y", 1.0)),
                rotation_deg=float(global_xform.get("rotation_deg", 0.0)),
                flip_h=bool(global_xform.get("flip_h", False)),
                flip_v=bool(global_xform.get("flip_v", False)),
                crop_top=float(global_xform.get("crop_top", 0.0)),
                crop_bottom=float(global_xform.get("crop_bottom", 0.0)),
                crop_left=float(global_xform.get("crop_left", 0.0)),
                crop_right=float(global_xform.get("crop_right", 0.0)),
                translate_x=float(global_xform.get("translate_x", 0.0)),
                translate_y=float(global_xform.get("translate_y", 0.0)),
                target_aspect=None,
            )
    cur = apply_color_filters(cur, getattr(cue, "color_fx", None))
    return transform_layer_image(
        cur,
        scale_x=float(getattr(cue, "scale_x", 1.0)),
        scale_y=float(getattr(cue, "scale_y", 1.0)),
        rotation_deg=float(getattr(cue, "rotation_deg", 0.0)),
        flip_h=bool(getattr(cue, "flip_h", False)),
        flip_v=bool(getattr(cue, "flip_v", False)),
        crop_top=float(getattr(cue, "crop_top", 0.0)),
        crop_bottom=float(getattr(cue, "crop_bottom", 0.0)),
        crop_left=float(getattr(cue, "crop_left", 0.0)),
        crop_right=float(getattr(cue, "crop_right", 0.0)),
        translate_x=float(getattr(cue, "translate_x", 0.0)),
        translate_y=float(getattr(cue, "translate_y", 0.0)),
        target_aspect=target_aspect,
    )


def _is_convex_quad(pts: list[tuple[float, float]]) -> bool:
    if len(pts) != 4:
        return False
    signs: list[int] = []
    for i in range(4):
        x0, y0 = pts[i]
        x1, y1 = pts[(i + 1) % 4]
        x2, y2 = pts[(i + 2) % 4]
        cross = (x1 - x0) * (y2 - y1) - (y1 - y0) * (x2 - x1)
        if abs(cross) < 1e-6:
            return False
        signs.append(1 if cross > 0 else -1)
    return len(set(signs)) == 1


def _solve_affine_triangle(
    src: tuple[QPointF, QPointF, QPointF],
    dst: tuple[QPointF, QPointF, QPointF],
) -> QTransform | None:
    """Solve exact 2D affine QTransform mapping 3 source pixels -> 3 destination screen points."""
    u0, v0 = src[0].x(), src[0].y()
    u1, v1 = src[1].x(), src[1].y()
    u2, v2 = src[2].x(), src[2].y()
    du1, dv1 = u1 - u0, v1 - v0
    du2, dv2 = u2 - u0, v2 - v0
    det = du1 * dv2 - du2 * dv1
    if abs(det) < 1e-5:
        return None
    inv_det = 1.0 / det

    x0, y0 = dst[0].x(), dst[0].y()
    x1, y1 = dst[1].x(), dst[1].y()
    x2, y2 = dst[2].x(), dst[2].y()
    dx1, dy1 = x1 - x0, y1 - y0
    dx2, dy2 = x2 - x0, y2 - y0

    m11 = (dx1 * dv2 - dx2 * dv1) * inv_det
    m21 = (du1 * dx2 - du2 * dx1) * inv_det
    m31 = x0 - m11 * u0 - m21 * v0

    m12 = (dy1 * dv2 - dy2 * dv1) * inv_det
    m22 = (du1 * dy2 - du2 * dy1) * inv_det
    m32 = y0 - m12 * u0 - m22 * v0

    return QTransform(m11, m12, m21, m22, m31, m32)


def _draw_warped_triangle(
    painter: QPainter,
    img: QImage,
    src_pts: tuple[QPointF, QPointF, QPointF],
    dst_pts: tuple[QPointF, QPointF, QPointF],
) -> None:
    xform = _solve_affine_triangle(src_pts, dst_pts)
    if xform is None:
        return
    # Expand clip boundary 0.6px from triangle centroid so adjacent sub-triangles seal without cracks
    cx = (dst_pts[0].x() + dst_pts[1].x() + dst_pts[2].x()) / 3.0
    cy = (dst_pts[0].y() + dst_pts[1].y() + dst_pts[2].y()) / 3.0
    clip_pts: list[QPointF] = []
    for dp in dst_pts:
        vx = dp.x() - cx
        vy = dp.y() - cy
        mag = (vx * vx + vy * vy) ** 0.5
        if mag > 1e-4:
            clip_pts.append(QPointF(dp.x() + (vx / mag) * 0.6, dp.y() + (vy / mag) * 0.6))
        else:
            clip_pts.append(dp)
    clip_path = QPainterPath()
    clip_path.addPolygon(QPolygonF(clip_pts))

    us = [p.x() for p in src_pts]
    vs = [p.y() for p in src_pts]
    iw, ih = float(img.width()), float(img.height())
    u_min = max(0.0, min(us) - 2.0)
    v_min = max(0.0, min(vs) - 2.0)
    u_max = min(iw, max(us) + 2.0)
    v_max = min(ih, max(vs) + 2.0)
    if u_max <= u_min or v_max <= v_min:
        return
    src_rect = QRectF(u_min, v_min, u_max - u_min, v_max - v_min)

    painter.save()
    painter.setRenderHint(QPainter.SmoothPixmapTransform, True)
    painter.setClipPath(clip_path)
    painter.setTransform(xform, True)
    painter.drawImage(src_rect, img, src_rect)
    painter.restore()


def _is_axis_aligned_rect_surface(grid: list[list[dict[str, float]]]) -> bool:
    """Return True if a 2x2 grid is an unwarped axis-aligned rectangle with standard UVs."""
    if len(grid) != 2 or len(grid[0]) != 2 or len(grid[1]) != 2:
        return False
    p00, p01 = grid[0][0], grid[0][1]
    p10, p11 = grid[1][0], grid[1][1]
    eps = 1e-4
    return (
        abs(p00["x"] - p10["x"]) < eps
        and abs(p01["x"] - p11["x"]) < eps
        and abs(p00["y"] - p01["y"]) < eps
        and abs(p10["y"] - p11["y"]) < eps
        and abs(p00.get("u", 0.0) - 0.0) < eps
        and abs(p00.get("v", 0.0) - 0.0) < eps
        and abs(p01.get("u", 1.0) - 1.0) < eps
        and abs(p01.get("v", 0.0) - 0.0) < eps
        and abs(p10.get("u", 0.0) - 0.0) < eps
        and abs(p10.get("v", 1.0) - 1.0) < eps
        and abs(p11.get("u", 1.0) - 1.0) < eps
        and abs(p11.get("v", 1.0) - 1.0) < eps
    )


def _draw_image_warped_to_surface(
    painter: QPainter,
    rect: QRectF,
    surf: ProjectionSurface,
    img: QImage,
) -> None:
    """Draw img mapped cleanly via bilinear corner-pin / N x M 4-triangle mesh (no projective flip)."""
    grid = surf.control_points
    rows = len(grid)
    cols = len(grid[0]) if rows else 0
    if rows < 2 or cols < 2 or img.isNull():
        return

    if _is_axis_aligned_rect_surface(grid):
        p00, p11 = grid[0][0], grid[1][1]
        dst = QRectF(
            rect.left() + p00["x"] * rect.width(),
            rect.top() + p00["y"] * rect.height(),
            (p11["x"] - p00["x"]) * rect.width(),
            (p11["y"] - p00["y"]) * rect.height(),
        )
        painter.save()
        painter.setRenderHint(QPainter.SmoothPixmapTransform, True)
        painter.drawImage(dst, img)
        painter.restore()
        return

    if rows == 2 and cols == 2:
        p00, p01 = grid[0][0], grid[0][1]
        p10, p11 = grid[1][0], grid[1][1]
        iw, ih = float(img.width()), float(img.height())
        s_poly = QPolygonF([
            QPointF(p00["u"] * iw, p00["v"] * ih),
            QPointF(p01["u"] * iw, p01["v"] * ih),
            QPointF(p11["u"] * iw, p11["v"] * ih),
            QPointF(p10["u"] * iw, p10["v"] * ih),
        ])
        d_pts = [
            QPointF(rect.left() + p00["x"] * rect.width(), rect.top() + p00["y"] * rect.height()),
            QPointF(rect.left() + p01["x"] * rect.width(), rect.top() + p01["y"] * rect.height()),
            QPointF(rect.left() + p11["x"] * rect.width(), rect.top() + p11["y"] * rect.height()),
            QPointF(rect.left() + p10["x"] * rect.width(), rect.top() + p10["y"] * rect.height()),
        ]
        cross_signs = []
        for i in range(4):
            a, b, c = d_pts[i], d_pts[(i + 1) % 4], d_pts[(i + 2) % 4]
            cross = (b.x() - a.x()) * (c.y() - b.y()) - (b.y() - a.y()) * (c.x() - b.x())
            cross_signs.append(cross)
        is_convex = all(cr > 1e-3 for cr in cross_signs) or all(cr < -1e-3 for cr in cross_signs)
        if is_convex:
            xform = QTransform()
            if QTransform.quadToQuad(s_poly, QPolygonF(d_pts), xform):
                painter.save()
                painter.setRenderHint(QPainter.SmoothPixmapTransform, True)
                painter.setTransform(xform, True)
                painter.drawImage(0, 0, img)
                painter.restore()
                return

    # Subdivide each mesh cell into 4x4 micro-quads (capped at 17x17) so piecewise-affine
    # triangle warping stays smooth without polygonal kinks or projective 1/q blowup.
    sub_rows = min(17, (rows - 1) * 4 + 1)
    sub_cols = min(17, (cols - 1) * 4 + 1)
    if sub_rows > rows or sub_cols > cols:
        grid = subdivide_grid_axis(grid, sub_rows, sub_cols)
        rows = len(grid)
        cols = len(grid[0])

    iw, ih = float(img.width()), float(img.height())

    # N x M 4-triangle centroid fan per cell (bilinear, tear-free)
    for r in range(rows - 1):
        for c in range(cols - 1):
            p00, p01 = grid[r][c], grid[r][c + 1]
            p10, p11 = grid[r + 1][c], grid[r + 1][c + 1]

            s00 = QPointF(p00["u"] * iw, p00["v"] * ih)
            s01 = QPointF(p01["u"] * iw, p01["v"] * ih)
            s11 = QPointF(p11["u"] * iw, p11["v"] * ih)
            s10 = QPointF(p10["u"] * iw, p10["v"] * ih)
            sc = QPointF(
                0.25 * (s00.x() + s01.x() + s11.x() + s10.x()),
                0.25 * (s00.y() + s01.y() + s11.y() + s10.y()),
            )

            d00 = QPointF(rect.left() + p00["x"] * rect.width(), rect.top() + p00["y"] * rect.height())
            d01 = QPointF(rect.left() + p01["x"] * rect.width(), rect.top() + p01["y"] * rect.height())
            d11 = QPointF(rect.left() + p11["x"] * rect.width(), rect.top() + p11["y"] * rect.height())
            d10 = QPointF(rect.left() + p10["x"] * rect.width(), rect.top() + p10["y"] * rect.height())
            dc = QPointF(
                0.25 * (d00.x() + d01.x() + d11.x() + d10.x()),
                0.25 * (d00.y() + d01.y() + d11.y() + d10.y()),
            )

            for tri_s, tri_d in (
                ((s00, s01, sc), (d00, d01, dc)),
                ((s01, s11, sc), (d01, d11, dc)),
                ((s11, s10, sc), (d11, d10, dc)),
                ((s10, s00, sc), (d10, d00, dc)),
            ):
                _draw_warped_triangle(painter, img, tri_s, tri_d)


def paint_surfaces_onto_qpainter(
    painter: QPainter,
    rect: QRectF,
    show: Show | None,
    manager: VideoStageManager,
    include_audition: bool = False,
    target_display_index: int | None = None,
) -> None:
    """Render warped Video/Image/Text layers, Test Pattern image, and surface Vignettes."""
    painter.fillRect(rect, QColor("#000000"))
    if show is None:
        return

    surface_map = {s.id: s for s in show.surfaces}

    # Test pattern image underneath or over empty surfaces when enabled
    if manager.test_pattern:
        for surf in show.surfaces:
            if target_display_index is not None and surf.display_index != target_display_index:
                continue
            card = manager.get_test_card(surf)
            _draw_image_warped_to_surface(painter, rect, surf, card)

    for layer in manager.snapshot_layers(include_audition=include_audition):
        surf = surface_map.get(layer.surface_id)
        if surf is None:
            continue
        if target_display_index is not None and surf.display_index != target_display_index:
            continue
        op = manager.effective_opacity(layer)
        if op <= 0.001:
            continue
        painter.save()
        painter.setOpacity(op)
        if layer.blend_mode == "screen":
            painter.setCompositionMode(QPainter.CompositionMode_Screen)
        elif layer.blend_mode == "additive":
            painter.setCompositionMode(QPainter.CompositionMode_Plus)
        elif layer.blend_mode == "multiply":
            painter.setCompositionMode(QPainter.CompositionMode_Multiply)

        if layer.image is not None:
            cue = _CueOverrideProxy(layer.cue_ref, layer.live_overrides) if layer.live_overrides else layer.cue_ref
            is_media_vis = isinstance(layer.cue_ref, (VideoCue, ImageCue))
            gx = getattr(show.settings, "global_video_transform", None) if is_media_vis else None
            gfx = getattr(show.settings, "global_color_fx", None) if is_media_vis else None
            img_to_draw = apply_chained_layer_transform(
                layer.image,
                cue,
                global_xform=gx,
                global_color_fx=gfx,
                target_aspect=rect.width() / max(1.0, rect.height()),
            )
            # When drawing a warped mesh at <100% opacity, render the mesh opaque into an offscreen
            # buffer first so adjacent triangle overlap seams never double-blend as dark crisscrossing.
            if op < 0.999 and not _is_axis_aligned_rect_surface(surf.control_points):
                buf_w = max(1, int(round(rect.width())))
                buf_h = max(1, int(round(rect.height())))
                buf = QImage(buf_w, buf_h, QImage.Format_ARGB32_Premultiplied)
                buf.fill(Qt.transparent)
                bp = QPainter(buf)
                _draw_image_warped_to_surface(bp, QRectF(0.0, 0.0, float(buf_w), float(buf_h)), surf, img_to_draw)
                bp.end()
                painter.drawImage(rect, buf)
            else:
                _draw_image_warped_to_surface(painter, rect, surf, img_to_draw)
        else:
            xs = [pt["x"] for row in surf.control_points for pt in row]
            ys = [pt["y"] for row in surf.control_points for pt in row]
            target_rect = QRectF(
                rect.left() + min(xs) * rect.width(),
                rect.top() + min(ys) * rect.height(),
                max(10.0, (max(xs) - min(xs)) * rect.width()),
                max(10.0, (max(ys) - min(ys)) * rect.height()),
            )
            painter.fillRect(target_rect, QColor("#1E5631"))
            painter.setPen(QColor("#E6ECE8"))
            painter.drawText(target_rect, Qt.AlignCenter, f"VIDEO: {layer.cue_ref.name}")
        painter.restore()

    # Apply surface vignette masks over each surface
    for surf in show.surfaces:
        if target_display_index is not None and surf.display_index != target_display_index:
            continue
        mask = manager.get_vignette_mask(surf)
        if mask is not None:
            _draw_image_warped_to_surface(painter, rect, surf, mask)


class StageOutputWindow(QOpenGLWidget):
    """Stage Output OpenGL window (Fullscreen on projector or floating Windowed on 1-display setups)."""

    def __init__(
        self,
        show: Show,
        manager: VideoStageManager,
        display_index: int = 0,
        fullscreen: bool = True,
        include_audition: bool = False,
    ) -> None:
        flags = (
            (Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint)
            if fullscreen
            else Qt.Window
        )
        super().__init__(None, flags)
        self._show = show
        self._manager = manager
        self._display_index = display_index
        self._fullscreen = fullscreen
        self._include_audition = bool(include_audition)
        self.setCursor(Qt.BlankCursor)
        mod = "Cmd" if sys.platform == "darwin" else "Ctrl"
        self.setWindowTitle(
            "QCue Audition Video Output"
            if self._include_audition
            else f"QCue Stage Output (Press {mod}+O or F11 to hide)"
        )
        self.position_on_display(display_index, fullscreen=fullscreen)

    @property
    def display_index(self) -> int:
        return self._display_index

    def position_on_display(self, display_index: int, fullscreen: bool | None = None) -> None:
        if fullscreen is not None:
            self._fullscreen = fullscreen
        screens = QGuiApplication.screens()
        if screens:
            self._display_index = max(0, min(int(display_index), len(screens) - 1))
            target_screen = screens[self._display_index]
        else:
            self._display_index = 0
            target_screen = None

        flags = (
            (Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint)
            if self._fullscreen
            else Qt.Window
        )
        if self.windowFlags() != flags:
            was_visible = self.isVisible()
            self.setWindowFlags(flags)
            if was_visible:
                self.show()

        if target_screen is not None:
            geom = target_screen.geometry()
            if self.windowHandle() is not None:
                self.windowHandle().setScreen(target_screen)
            if self._fullscreen:
                self.setGeometry(geom)
            else:
                w = min(800, max(480, geom.width() // 2))
                h = int(w * 9 / 16)
                self.setGeometry(geom.right() - w - 24, geom.top() + 48, w, h)

    def set_show(self, show: Show) -> None:
        self._show = show

    def paintGL(self) -> None:
        """Render warped surfaces inside QOpenGLWidget's active GL framebuffer."""
        painter = QPainter(self)
        paint_surfaces_onto_qpainter(
            painter,
            QRectF(self.rect()),
            self._show,
            self._manager,
            include_audition=self._include_audition,
            target_display_index=(None if self._include_audition else self._display_index),
        )
        painter.end()


class StagePreviewWidget(QWidget):
    """Operator thumbnail preview matching output display aspect, with fast 320p proxy video scrub."""

    _frame_ready = Signal(str, object)

    def __init__(self, manager: VideoStageManager, parent=None) -> None:
        super().__init__(parent)
        self._manager = manager
        self._show: Show | None = None
        self._display_index: int = 0
        self._preview_cue: VideoCue | ImageCue | TextCue | None = None
        self._preview_image: QImage | None = None
        self._preview_sig: str = ""
        self._pending_vid_req: tuple[Path, Path | None, float, str] | None = None
        self._scrub_timer = QTimer(self)
        self._scrub_timer.setSingleShot(True)
        self._scrub_timer.setInterval(40)
        self._scrub_timer.timeout.connect(self._run_async_video_frame)
        self._frame_ready.connect(self._on_async_frame_ready)
        self.setMinimumSize(240, 135)

    def set_show(self, show: Show) -> None:
        self._show = show
        self.update()

    def set_display_index(self, idx: int) -> None:
        self._display_index = max(0, int(idx))
        self.update()

    def _on_async_frame_ready(self, sig: str, img_obj: object) -> None:
        if sig == self._preview_sig and isinstance(img_obj, QImage):
            self._preview_image = img_obj
            self.update()

    def _run_async_video_frame(self) -> None:
        req = self._pending_vid_req
        if req is None:
            return
        resolved, project_root, pos_sec, sig = req
        proxy = ensure_preview_proxy_async(resolved, project_root=project_root)
        target_path = proxy if (proxy is not None and proxy.exists()) else resolved

        def _fetch() -> None:
            img = extract_video_thumbnail(target_path, pos_sec=pos_sec)
            if img is not None:
                self._frame_ready.emit(sig, img)

        threading.Thread(target=_fetch, daemon=True, name="ShowCuePreviewScrub").start()

    def set_preview_cue(
        self,
        cue: VideoCue | ImageCue | TextCue | None,
        project_root: Path | None = None,
        scrub_pos_ms: float = 200.0,
    ) -> None:
        self._preview_cue = cue
        if cue is None:
            self._preview_image = None
            self._preview_sig = ""
            self.update()
            return

        if isinstance(cue, TextCue):
            show_name = self._show.show_name if self._show else "ShowCue"
            sig = f"text:{_text_cue_signature(cue, show_name)}"
            if sig != self._preview_sig:
                self._preview_image = rasterize_text_cue(cue, show_name=show_name)
                self._preview_sig = sig
        elif isinstance(cue, ImageCue):
            resolved = resolve_media_path(cue.file_path, project_root)
            sig = f"img:{resolved}"
            if sig != self._preview_sig:
                img = None
                if resolved and resolved.exists():
                    loaded = QImage(str(resolved))
                    if not loaded.isNull():
                        img = loaded.convertToFormat(QImage.Format_RGBA8888)
                self._preview_image = img
                self._preview_sig = sig
        elif isinstance(cue, VideoCue):
            resolved = resolve_media_path(cue.file_path, project_root)
            bucket_ms = int(round(max(0.0, float(scrub_pos_ms))))
            sig = f"vid:{resolved}:{bucket_ms}"
            if sig != self._preview_sig:
                self._preview_sig = sig
                if resolved and resolved.exists():
                    proxy = ensure_preview_proxy_async(resolved, project_root=project_root)
                    if proxy is not None and proxy.exists():
                        self._pending_vid_req = (resolved, project_root, bucket_ms / 1000.0, sig)
                        self._scrub_timer.start()
                    elif self._preview_image is None:
                        self._preview_image = extract_video_thumbnail(resolved, pos_sec=bucket_ms / 1000.0)
                    else:
                        self._pending_vid_req = (resolved, project_root, bucket_ms / 1000.0, sig)
                        self._scrub_timer.start()
                else:
                    self._preview_image = None
        self.update()

    def target_aspect_ratio(self) -> float:
        screens = QGuiApplication.screens()
        if screens:
            idx = max(0, min(self._display_index, len(screens) - 1))
            g = screens[idx].geometry()
            if g.height() > 0:
                return max(0.5, g.width() / g.height())
        return 16.0 / 9.0

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        outer = QRectF(self.rect())
        painter.fillRect(outer, QColor("#040605"))

        ar = self.target_aspect_ratio()
        avail_w = max(1.0, outer.width() - 4.0)
        avail_h = max(1.0, outer.height() - 4.0)
        if avail_w / avail_h > ar:
            draw_h = avail_h
            draw_w = draw_h * ar
        else:
            draw_w = avail_w
            draw_h = draw_w / ar
        stage_rect = QRectF(
            outer.center().x() - draw_w / 2.0,
            outer.center().y() - draw_h / 2.0,
            draw_w,
            draw_h,
        )

        live_layers = self._manager.snapshot_layers(include_audition=True)
        if live_layers or self._manager.test_pattern or self._preview_cue is None or self._show is None:
            paint_surfaces_onto_qpainter(
                painter, stage_rect, self._show, self._manager, include_audition=True
            )
        else:
            painter.fillRect(stage_rect, QColor("#000000"))
            surf = next((s for s in self._show.surfaces if s.id == self._preview_cue.surface_id), None)
            if surf is not None and self._preview_image is not None:
                cue = self._preview_cue
                op = max(0.0, min(1.0, float(getattr(cue, "opacity", 1.0))))
                if op > 0.001:
                    painter.save()
                    painter.setOpacity(op)
                    is_media_vis = self._show is not None and isinstance(cue, (VideoCue, ImageCue))
                    gx = getattr(self._show.settings, "global_video_transform", None) if is_media_vis else None
                    gfx = getattr(self._show.settings, "global_color_fx", None) if is_media_vis else None
                    img_to_draw = apply_chained_layer_transform(
                        self._preview_image,
                        cue,
                        global_xform=gx,
                        global_color_fx=gfx,
                        target_aspect=ar,
                    )
                    _draw_image_warped_to_surface(painter, stage_rect, surf, img_to_draw)
                    painter.restore()
            if surf is not None:
                mask = self._manager.get_vignette_mask(surf)
                if mask is not None:
                    _draw_image_warped_to_surface(painter, stage_rect, surf, mask)

        painter.setPen(QPen(QColor("#2E7D4B"), 1))
        painter.drawRect(stage_rect.adjusted(0, 0, -0.5, -0.5))
        painter.end()
