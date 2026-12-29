"""Interactive Parametric EQ curve, big-handle Waveform scrubber, and dialed Audio FX Inspector (Tab 2)."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

import numpy as np

from PySide6.QtCore import QPoint, QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QBrush, QColor, QPainter, QPainterPath, QPen, QPolygonF
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QScrollBar,
    QSlider,
    QSpinBox,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from core.show_model import (
    AudioCue,
    MediaCue,
    Show,
    VideoCue,
    default_audio_fx,
    make_relative_media_path,
    resolve_media_path,
)
from media.audio_engine import AudioEngine, discover_audio_output_devices, interpolate_pan, interpolate_volume_db
from media.waveform import WaveformData, extract_peaks_async
from ui.slider_utils import enable_right_click_reset


BAND_COLORS = ["#50C878", "#4DA3FF", "#E5A00D", "#D97BFF", "#FF6B6B"]


def format_mm_ss_ms(ms: float | int) -> str:
    """Format milliseconds as MM:SS:MS (00:00:000)."""
    total_ms = max(0, int(round(ms)))
    m, rem = divmod(total_ms, 60_000)
    s, ms_rem = divmod(rem, 1000)
    return f"{m:02d}:{s:02d}:{ms_rem:03d}"


def parse_mm_ss_ms(text: str) -> int | None:
    """Parse MM:SS:MS (or MM:SS / ms) into integer milliseconds."""
    s = text.strip()
    if not s:
        return None
    parts = s.split(":")
    try:
        if len(parts) == 3:
            return max(0, int(parts[0]) * 60_000 + int(parts[1]) * 1000 + int(parts[2]))
        if len(parts) == 2:
            return max(0, int(parts[0]) * 60_000 + int(float(parts[1]) * 1000))
        return max(0, int(float(s)))
    except ValueError:
        return None


def format_volume_dot_label(db_value: float) -> str:
    """Format volume dot level with explicit #.# dB unit."""
    return f"{float(db_value):+.1f} dB"


def format_pan_dot_label(pan: float) -> str:
    """Format stereo pan (-1.0 Left .. +1.0 Right) as percentage ('100% L', '0% C', '75% R')."""
    val = max(-1.0, min(1.0, float(pan)))
    pct = int(round(abs(val) * 100.0))
    if pct == 0:
        return "0% C"
    return f"{pct}% {'L' if val < 0 else 'R'}"


def evaluate_eq_response_db(fx: dict[str, Any], freq_hz: float) -> float:
    """Compute combined HPF + 5-band parametric EQ + LPF magnitude response in dB."""
    f = max(10.0, float(freq_hz))
    total_db = 0.0

    hpf = fx.get("hpf") or {}
    if hpf.get("enabled"):
        fc = max(10.0, float(hpf.get("freq_hz", 35.0)))
        slope = max(6.0, min(36.0, float(hpf.get("slope_db", 12.0))))
        if f < fc:
            octaves = math.log2(fc / f)
            total_db -= min(36.0, octaves * slope)

    lpf = fx.get("lpf") or {}
    if lpf.get("enabled"):
        fc = max(100.0, float(lpf.get("freq_hz", 20000.0)))
        slope = max(6.0, min(36.0, float(lpf.get("slope_db", 12.0))))
        if f > fc:
            octaves = math.log2(f / fc)
            total_db -= min(36.0, octaves * slope)

    if fx.get("eq_enabled", True):
        for band in fx.get("eq_bands") or []:
            if not band.get("enabled"):
                continue
            f0 = max(20.0, float(band.get("freq_hz", 1000.0)))
            bw_hz = max(10.0, float(band.get("bandwidth_hz", 200.0)))
            gain = float(band.get("gain_db", 0.0))
            if abs(gain) < 1e-3:
                continue
            # Convert Hz bandwidth to octave sigma around center frequency f0
            bw_oct = max(0.15, math.log2((f0 + bw_hz * 0.5) / max(10.0, f0 - bw_hz * 0.45)))
            dist_oct = math.log2(f / f0)
            total_db += gain * math.exp(-0.5 * (dist_oct / (bw_oct * 0.55)) ** 2)

    return max(-24.0, min(24.0, total_db))


def evaluate_limiter_transfer_db(comp: dict[str, Any], input_db: float) -> float:
    """Adobe Audition-style True Peak Limiter transfer function: Input Boost -> Max Amplitude ceiling (-80..0 dB)."""
    x = max(-80.0, min(0.0, float(input_db)))
    if not comp.get("enabled"):
        return x
    makeup = float(comp.get("makeup_db", 0.0))
    ceiling = float(comp.get("ceiling_db", -0.3))
    return max(-80.0, min(ceiling, x + makeup))


class DynamicsCurveWidget(QWidget):
    """Adobe Audition-style Peak Limiter transfer curve with draggable Threshold/Ceiling & GR meter."""

    dynamics_changed = Signal()

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setMinimumHeight(105)
        self._comp: dict[str, Any] | None = None
        self._dragging = False
        self._live_in_db: float = -48.0

    def set_comp(self, comp: dict[str, Any] | None) -> None:
        self._comp = comp
        self.update()

    def set_live_input_db(self, db: float) -> None:
        self._live_in_db = max(-48.0, min(0.0, float(db)))
        self.update()

    def _db_to_x(self, db: float) -> float:
        w = max(20.0, self.width() - 32.0)
        return 8.0 + ((max(-80.0, min(0.0, db)) + 80.0) / 80.0) * w

    def _x_to_db(self, x: float) -> float:
        w = max(20.0, self.width() - 32.0)
        norm = max(0.0, min(1.0, (x - 8.0) / w))
        return round(-80.0 + norm * 80.0, 1)

    def _db_to_y(self, db: float) -> float:
        h = max(20.0, self.height() - 16.0)
        norm = (0.0 - max(-80.0, min(0.0, db))) / 80.0
        return 8.0 + norm * h

    def _y_to_db(self, y: float) -> float:
        h = max(20.0, self.height() - 16.0)
        norm = max(0.0, min(1.0, (y - 8.0) / h))
        return round(0.0 - norm * 80.0, 1)

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.fillRect(self.rect(), QColor("#040605"))

        # Grid & 1:1 unity reference
        p.setPen(QPen(QColor("#141C17"), 1))
        for db in (-60.0, -40.0, -20.0):
            gx, gy = self._db_to_x(db), self._db_to_y(db)
            p.drawLine(int(gx), 8, int(gx), self.height() - 8)
            p.drawLine(8, int(gy), self.width() - 24, int(gy))
        p.setPen(QPen(QColor("#34443A"), 1, Qt.DashLine))
        p.drawLine(
            int(self._db_to_x(-80.0)),
            int(self._db_to_y(-80.0)),
            int(self._db_to_x(0.0)),
            int(self._db_to_y(0.0)),
        )

        comp = self._comp or {}
        path = QPainterPath()
        steps = 80
        for i in range(steps + 1):
            in_db = -80.0 + i
            out_db = evaluate_limiter_transfer_db(comp, in_db)
            pt = QPointF(self._db_to_x(in_db), self._db_to_y(out_db))
            if i == 0:
                path.moveTo(pt)
            else:
                path.lineTo(pt)
        c_col = QColor("#50C878") if comp.get("enabled") else QColor("#4D5E53")
        p.setPen(QPen(c_col, 2.2))
        p.drawPath(path)

        # Ceiling horizontal dashed line & draggable Max Amplitude / Input Boost node
        ceiling = float(comp.get("ceiling_db", -0.3))
        boost = float(comp.get("makeup_db", 0.0))
        cy = self._db_to_y(ceiling)
        p.setPen(QPen(QColor("#FF3B30"), 1.2, Qt.DashLine))
        p.drawLine(8, int(cy), self.width() - 24, int(cy))

        knee_in_db = max(-80.0, min(0.0, ceiling - boost))
        tx = self._db_to_x(knee_in_db)
        p.setBrush(QColor("#FFD166"))
        p.setPen(QPen(QColor("#000000"), 1.5))
        p.drawEllipse(QPointF(tx, cy), 5.5, 5.5)

        p.setPen(QPen(QColor("#9CB3A4"), 1))
        p.drawText(12, 20, f"Max Amp: {ceiling:.1f} dB  |  Boost: +{boost:.0f} dB")

        # Right-side Output / Gain-Reduction visual feedback bar
        bar_x = self.width() - 18
        bar_h = max(10, self.height() - 16)
        p.fillRect(bar_x, 8, 12, bar_h, QColor("#101713"))
        out_live = evaluate_limiter_transfer_db(comp, self._live_in_db)
        gr = max(0.0, self._live_in_db + float(comp.get("makeup_db", 0.0)) - out_live) if comp.get("enabled") else 0.0
        out_frac = max(0.0, min(1.0, (out_live + 48.0) / 48.0))
        fill_h = int(bar_h * out_frac)
        p.fillRect(bar_x + 1, 8 + bar_h - fill_h, 5, fill_h, QColor("#50C878"))
        gr_h = int(bar_h * min(1.0, gr / 24.0))
        p.fillRect(bar_x + 7, 8, 4, gr_h, QColor("#FF9F1C"))

    def mousePressEvent(self, event) -> None:
        if self._comp is None or event.button() != Qt.LeftButton:
            return
        self._dragging = True
        self._apply_pos(event.position())

    def mouseMoveEvent(self, event) -> None:
        if self._dragging and self._comp is not None:
            self._apply_pos(event.position())

    def mouseReleaseEvent(self, event) -> None:
        self._dragging = False

    def _apply_pos(self, pos: QPointF) -> None:
        if self._comp is None:
            return
        self._comp["enabled"] = True
        ceiling = max(-80.0, min(0.0, self._y_to_db(pos.y())))
        in_db = self._x_to_db(pos.x())
        boost = round(max(0.0, min(24.0, ceiling - in_db)), 0)
        self._comp["ceiling_db"] = ceiling
        self._comp["makeup_db"] = boost
        self.dynamics_changed.emit()
        self.update()


class ParametricEQWidget(QWidget):
    """Compact interactive 20Hz-20kHz logarithmic Parametric EQ curve editor."""

    eq_changed = Signal()

    MIN_FREQ = 20.0
    MAX_FREQ = 20000.0
    MAX_DB = 12.0

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setMinimumHeight(135)
        self._fx: dict[str, Any] | None = None
        self._selected_band: int = 0
        self._drag_band: int | None = None
        self._drag_filter: str | None = None  # "hpf" | "lpf"

    def _slope_to_y(self, slope_db: float) -> float:
        # Map 6..36 dB/oct across the lower-to-upper EQ graph
        clamped = max(6.0, min(36.0, float(slope_db)))
        norm = (36.0 - clamped) / 30.0
        return 14.0 + norm * max(10.0, self.height() - 28.0)

    def _y_to_slope(self, y: float) -> float:
        h = max(10.0, self.height() - 28.0)
        norm = max(0.0, min(1.0, (y - 14.0) / h))
        return round(36.0 - norm * 30.0, 1)

    def set_fx(self, fx: dict[str, Any] | None) -> None:
        self._fx = fx
        self.update()

    @property
    def selected_band(self) -> int:
        return self._selected_band

    def _freq_to_x(self, freq: float) -> float:
        f = max(self.MIN_FREQ, min(self.MAX_FREQ, freq))
        frac = math.log10(f / self.MIN_FREQ) / math.log10(self.MAX_FREQ / self.MIN_FREQ)
        return 10.0 + frac * max(10.0, self.width() - 20.0)

    def _x_to_freq(self, x: float) -> float:
        w = max(10.0, self.width() - 20.0)
        frac = max(0.0, min(1.0, (x - 10.0) / w))
        return round(self.MIN_FREQ * math.pow(self.MAX_FREQ / self.MIN_FREQ, frac), 1)

    def _db_to_y(self, db: float) -> float:
        clamped = max(-self.MAX_DB, min(self.MAX_DB, db))
        norm = (self.MAX_DB - clamped) / (2.0 * self.MAX_DB)
        return 10.0 + norm * max(10.0, self.height() - 24.0)

    def _y_to_db(self, y: float) -> float:
        h = max(10.0, self.height() - 24.0)
        norm = max(0.0, min(1.0, (y - 10.0) / h))
        return round(self.MAX_DB - norm * (2.0 * self.MAX_DB), 1)

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        w, h = self.width(), self.height()
        painter.fillRect(self.rect(), QColor("#040605"))

        # Log frequency grid
        for gf, lbl in ((50, "50"), (100, "100"), (250, "250"), (500, "500"), (1000, "1k"), (2500, "2.5k"), (5000, "5k"), (10000, "10k")):
            gx = int(self._freq_to_x(gf))
            painter.setPen(QPen(QColor("#141C17"), 1))
            painter.drawLine(gx, 4, gx, h - 14)
            painter.setPen(QPen(QColor("#4D5E53"), 1))
            painter.drawText(gx - 8, h - 2, lbl)

        # 0 dB centerline & +/-9 dB lines
        y0 = int(self._db_to_y(0.0))
        painter.setPen(QPen(QColor("#26352B"), 1))
        painter.drawLine(6, y0, w - 6, y0)
        painter.setPen(QPen(QColor("#121A15"), 1, Qt.DotLine))
        painter.drawLine(6, int(self._db_to_y(6.0)), w - 6, int(self._db_to_y(6.0)))
        painter.drawLine(6, int(self._db_to_y(-6.0)), w - 6, int(self._db_to_y(-6.0)))

        if not self._fx:
            return

        # Live combined curve path + emerald fill
        steps = max(60, w // 3)
        curve_path = QPainterPath()
        fill_path = QPainterPath()
        first_x = self._freq_to_x(self.MIN_FREQ)
        fill_path.moveTo(first_x, y0)

        for i in range(steps + 1):
            frac = i / steps
            freq = self.MIN_FREQ * math.pow(self.MAX_FREQ / self.MIN_FREQ, frac)
            x = self._freq_to_x(freq)
            y = self._db_to_y(evaluate_eq_response_db(self._fx, freq))
            if i == 0:
                curve_path.moveTo(x, y)
            else:
                curve_path.lineTo(x, y)
            fill_path.lineTo(x, y)

        fill_path.lineTo(self._freq_to_x(self.MAX_FREQ), y0)
        fill_path.closeSubpath()
        painter.fillPath(fill_path, QColor(30, 86, 49, 85))
        painter.setPen(QPen(QColor("#50C878"), 2))
        painter.drawPath(curve_path)

        # 5 draggable parametric nodes + draggable HPF / LPF dots when enabled
        eq_on = bool(self._fx.get("eq_enabled", True))
        bands = self._fx.get("eq_bands") or []
        for idx, band in enumerate(bands[:5]):
            bx = self._freq_to_x(float(band.get("freq_hz", 1000.0)))
            by = self._db_to_y(float(band.get("gain_db", 0.0)))
            color = QColor(BAND_COLORS[idx % len(BAND_COLORS)])
            if not (eq_on and band.get("enabled")):
                color.setAlpha(100)
            radius = 7 if idx == self._selected_band else 5.5
            painter.setBrush(color)
            painter.setPen(QPen(QColor("#FFFFFF" if idx == self._selected_band else "#000000"), 1.5))
            painter.drawEllipse(QPointF(bx, by), radius, radius)
            painter.setPen(QPen(QColor("#E6ECE8"), 1))
            painter.drawText(int(bx + 7), int(by - 4), str(idx + 1))

        hpf = self._fx.get("hpf") or {}
        if hpf.get("enabled"):
            hx = self._freq_to_x(float(hpf.get("freq_hz", 35.0)))
            hy = self._slope_to_y(float(hpf.get("slope_db", 12.0)))
            painter.setBrush(QColor("#00E5FF"))
            painter.setPen(QPen(QColor("#000000"), 1.5))
            painter.drawEllipse(QPointF(hx, hy), 6.5, 6.5)
            painter.setPen(QPen(QColor("#00E5FF"), 1))
            painter.drawText(int(hx + 7), int(hy - 4), "HPF")

        lpf = self._fx.get("lpf") or {}
        if lpf.get("enabled"):
            lx = self._freq_to_x(float(lpf.get("freq_hz", 20000.0)))
            ly = self._slope_to_y(float(lpf.get("slope_db", 12.0)))
            painter.setBrush(QColor("#FF9F1C"))
            painter.setPen(QPen(QColor("#000000"), 1.5))
            painter.drawEllipse(QPointF(lx, ly), 6.5, 6.5)
            painter.setPen(QPen(QColor("#FF9F1C"), 1))
            painter.drawText(int(lx - 28), int(ly - 4), "LPF")

    def mousePressEvent(self, event) -> None:
        if not self._fx:
            return
        pos = event.position()
        is_right = event.button() == Qt.RightButton
        defaults = default_audio_fx()

        hpf = self._fx.get("hpf") or {}
        if hpf.get("enabled"):
            hx = self._freq_to_x(float(hpf.get("freq_hz", 35.0)))
            hy = self._slope_to_y(float(hpf.get("slope_db", 12.0)))
            if math.hypot(pos.x() - hx, pos.y() - hy) <= 14.0:
                if is_right:
                    d_hpf = defaults["hpf"]
                    hpf["freq_hz"] = d_hpf["freq_hz"]
                    hpf["slope_db"] = d_hpf["slope_db"]
                    self.eq_changed.emit()
                    self.update()
                else:
                    self._drag_filter = "hpf"
                return
        lpf = self._fx.get("lpf") or {}
        if lpf.get("enabled"):
            lx = self._freq_to_x(float(lpf.get("freq_hz", 20000.0)))
            ly = self._slope_to_y(float(lpf.get("slope_db", 12.0)))
            if math.hypot(pos.x() - lx, pos.y() - ly) <= 14.0:
                if is_right:
                    d_lpf = defaults["lpf"]
                    lpf["freq_hz"] = d_lpf["freq_hz"]
                    lpf["slope_db"] = d_lpf["slope_db"]
                    self.eq_changed.emit()
                    self.update()
                else:
                    self._drag_filter = "lpf"
                return

        bands = self._fx.get("eq_bands") or []
        best_idx = None
        best_dist = 18.0
        for idx, band in enumerate(bands[:5]):
            bx = self._freq_to_x(float(band.get("freq_hz", 1000.0)))
            by = self._db_to_y(float(band.get("gain_db", 0.0)))
            d = math.hypot(pos.x() - bx, pos.y() - by)
            if d < best_dist:
                best_dist = d
                best_idx = idx
        if best_idx is not None:
            self._selected_band = best_idx
            if is_right:
                d_bands = defaults["eq_bands"]
                if best_idx < len(d_bands):
                    bands[best_idx]["freq_hz"] = d_bands[best_idx]["freq_hz"]
                    bands[best_idx]["bandwidth_hz"] = d_bands[best_idx]["bandwidth_hz"]
                    bands[best_idx]["gain_db"] = d_bands[best_idx]["gain_db"]
                    bands[best_idx]["enabled"] = False
                self.eq_changed.emit()
                self.update()
                return
            self._drag_band = best_idx
            self.eq_changed.emit()
            self.update()

    def mouseMoveEvent(self, event) -> None:
        if not self._fx:
            return
        pos = event.position()
        if self._drag_filter == "hpf":
            hpf = self._fx.setdefault("hpf", {})
            hpf["freq_hz"] = round(max(20.0, min(2000.0, self._x_to_freq(pos.x()))), 1)
            hpf["slope_db"] = self._y_to_slope(pos.y())
            self.eq_changed.emit()
            self.update()
            return
        if self._drag_filter == "lpf":
            lpf = self._fx.setdefault("lpf", {})
            lpf["freq_hz"] = round(max(1000.0, min(20000.0, self._x_to_freq(pos.x()))), 1)
            lpf["slope_db"] = self._y_to_slope(pos.y())
            self.eq_changed.emit()
            self.update()
            return
        if self._drag_band is None:
            return
        bands = self._fx.get("eq_bands") or []
        if 0 <= self._drag_band < len(bands):
            self._fx["eq_enabled"] = True
            bands[self._drag_band]["enabled"] = True
            bands[self._drag_band]["freq_hz"] = self._x_to_freq(pos.x())
            bands[self._drag_band]["gain_db"] = self._y_to_db(pos.y())
            self.eq_changed.emit()
            self.update()

    def mouseReleaseEvent(self, event) -> None:
        self._drag_band = None
        self._drag_filter = None

    def mouseDoubleClickEvent(self, event) -> None:
        if not self._fx:
            return
        bands = self._fx.get("eq_bands") or []
        if 0 <= self._selected_band < len(bands):
            b = bands[self._selected_band]
            b["enabled"] = not bool(b.get("enabled", False))
            if not b["enabled"]:
                b["gain_db"] = 0.0
            self.eq_changed.emit()
            self.update()

    def wheelEvent(self, event) -> None:
        if not self._fx:
            return
        bands = self._fx.get("eq_bands") or []
        if 0 <= self._selected_band < len(bands):
            delta = event.angleDelta().y()
            b = bands[self._selected_band]
            bw = float(b.get("bandwidth_hz", 200.0))
            factor = 1.12 if delta > 0 else 0.89
            b["bandwidth_hz"] = round(max(15.0, min(5000.0, bw * factor)), 1)
            b["enabled"] = True
            self.eq_changed.emit()
            self.update()


class WaveformWidget(QWidget):
    """5-layer QPainter waveform with big Start/End trim handles, scrub, volume dots, and pan dots."""

    volume_points_changed = Signal()
    pan_points_changed = Signal()
    trim_changed = Signal(int, int)
    scrub_requested = Signal(float)  # position_ms
    zoom_changed = Signal(float, float)  # zoom_factor, scroll_frac (0..1)

    TRIM_HIT_PX = 14
    HANDLE_W = 16
    HANDLE_H = 22

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setMinimumHeight(180)
        self.setMouseTracking(True)
        self._cue: AudioCue | VideoCue | None = None
        self._waveform: WaveformData | None = None
        self._playhead_ms: float = 0.0
        self._zoom: float = 1.0
        self._view_start_ms: float = 0.0
        self._edit_volume_mode: bool = False
        self._edit_pan_mode: bool = False
        self._drag_dot_idx: int | None = None
        self._drag_pan_idx: int | None = None
        self._drag_slice_idx: int | None = None
        self._slice_flag_rects: list[tuple[int, QRectF]] = []
        self._drag_trim: str | None = None  # "start" | "end"
        self._scrubbing: bool = False
        self._panning_wave: bool = False
        self._pan_start_x: float = 0.0
        self._pan_start_view_ms: float = 0.0

    def set_edit_volume_mode(self, enabled: bool) -> None:
        self._edit_volume_mode = bool(enabled)
        self.update()

    def set_edit_pan_mode(self, enabled: bool) -> None:
        self._edit_pan_mode = bool(enabled)
        self.update()

    def set_cue(self, cue: AudioCue | VideoCue | None, waveform: WaveformData | None) -> None:
        self._cue = cue
        self._waveform = waveform
        self._playhead_ms = float(cue.start_time_ms) if cue else 0.0
        self._zoom = 1.0
        self._view_start_ms = 0.0
        self.zoom_changed.emit(1.0, 0.0)
        self.update()

    def set_waveform(self, waveform: WaveformData) -> None:
        self._waveform = waveform
        self.update()

    def set_playhead_ms(self, pos_ms: float) -> None:
        self._playhead_ms = max(0.0, pos_ms)
        self.update()

    def set_zoom(self, zoom: float, anchor_ms: float | None = None) -> None:
        dur = float(max(1, self._duration_ms()))
        old_span = dur / max(1.0, self._zoom)
        new_zoom = max(1.0, min(512.0, float(zoom)))
        new_span = dur / new_zoom
        if anchor_ms is None:
            anchor_ms = self._view_start_ms + old_span * 0.5
        rel = (anchor_ms - self._view_start_ms) / max(1.0, old_span)
        self._zoom = new_zoom
        max_start = max(0.0, dur - new_span)
        self._view_start_ms = max(0.0, min(max_start, anchor_ms - rel * new_span))
        scroll_frac = (self._view_start_ms / max_start) if max_start > 1e-6 else 0.0
        self.zoom_changed.emit(self._zoom, scroll_frac)
        self.update()

    def set_view_offset_frac(self, frac: float) -> None:
        dur = float(max(1, self._duration_ms()))
        span = dur / max(1.0, self._zoom)
        max_start = max(0.0, dur - span)
        self._view_start_ms = max(0.0, min(max_start, float(frac) * max_start))
        self.update()

    def _view_window(self) -> tuple[float, float]:
        dur = float(max(1, self._duration_ms()))
        span = dur / max(1.0, self._zoom)
        v_start = max(0.0, min(dur - span, self._view_start_ms))
        return v_start, v_start + span

    def _duration_ms(self) -> int:
        if self._waveform and self._waveform.duration_ms > 0:
            return self._waveform.duration_ms
        if self._cue and self._cue.duration_ms > 0:
            return self._cue.duration_ms
        return 10000

    def _ms_to_x(self, ms: float) -> float:
        v_start, v_end = self._view_window()
        span = max(1.0, v_end - v_start)
        return ((ms - v_start) / span) * max(1, self.width())

    def _x_to_ms(self, x: float) -> int:
        v_start, v_end = self._view_window()
        span = max(1.0, v_end - v_start)
        frac = max(0.0, min(1.0, x / max(1, self.width())))
        return int(round(v_start + frac * span))

    def _db_to_y(self, db: float) -> float:
        clamped = max(-60.0, min(12.0, db))
        norm = (12.0 - clamped) / 72.0
        return 16.0 + norm * max(10.0, self.height() - 32.0)

    def _y_to_db(self, y: float) -> float:
        h = max(10.0, self.height() - 32.0)
        norm = max(0.0, min(1.0, (y - 16.0) / h))
        return round(12.0 - norm * 72.0, 1)

    def _pan_to_y(self, pan: float) -> float:
        """Map -1.0 (Left) to bottom, 0.0 (Center) to mid, +1.0 (Right) to top."""
        clamped = max(-1.0, min(1.0, float(pan)))
        norm = (1.0 - clamped) / 2.0
        return 16.0 + norm * max(10.0, self.height() - 32.0)

    def _y_to_pan(self, y: float) -> float:
        h = max(10.0, self.height() - 32.0)
        norm = max(0.0, min(1.0, (y - 16.0) / h))
        return round(max(-1.0, min(1.0, 1.0 - norm * 2.0)), 2)

    def trim_handle_rects(self) -> tuple[QRectF, QRectF]:
        """Return (start_top_rect, end_top_rect) for big grab handles."""
        if self._cue is None:
            return QRectF(), QRectF()
        dur = self._duration_ms()
        sx = self._ms_to_x(self._cue.start_time_ms)
        ex = self._ms_to_x(self._cue.end_time_ms if self._cue.end_time_ms > 0 else dur)
        start_rect = QRectF(max(0.0, sx), 0.0, self.HANDLE_W, self.HANDLE_H)
        end_rect = QRectF(max(0.0, ex - self.HANDLE_W), 0.0, self.HANDLE_W, self.HANDLE_H)
        return start_rect, end_rect

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        w, h = self.width(), self.height()
        painter.fillRect(self.rect(), QColor("#040605"))
        dur = self._duration_ms()

        # Layer 1: Subtle grid markings & millisecond ruler across visible zoom window
        v_start, v_end = self._view_window()
        v_span = max(1.0, v_end - v_start)
        painter.setPen(QPen(QColor("#141C17"), 1))
        for step in range(1, 10):
            gx = int((step / 10.0) * w)
            painter.drawLine(gx, 0, gx, h)
            t_sec = (v_start + (step / 10.0) * v_span) / 1000.0
            painter.setPen(QPen(QColor("#4D5E53"), 1))
            painter.drawText(gx + 3, 12, f"{t_sec:.2f}s" if self._zoom > 2.0 else f"{t_sec:.1f}s")
            painter.setPen(QPen(QColor("#141C17"), 1))

        # Layer 2: Dual min/max peak amplitude bars across visible zoom window
        mid_y = h / 2.0
        if self._waveform is not None and self._waveform.bins > 0:
            painter.setPen(QPen(QColor("#1E5631"), 1))
            bins = self._waveform.bins
            amp_h = (h - 28) / 2.0
            b_start = (v_start / max(1, dur)) * bins
            b_span = (v_span / max(1, dur)) * bins
            for px in range(w):
                b0 = max(0, min(bins - 1, int(b_start + (px / max(1, w)) * b_span)))
                b1 = max(b0 + 1, min(bins, int(b_start + ((px + 1) / max(1, w)) * b_span) + 1))
                seg_max = float(np.max(self._waveform.maxs[b0:b1]))
                seg_min = float(np.min(self._waveform.mins[b0:b1]))
                y_top = mid_y - seg_max * amp_h
                y_bot = mid_y - seg_min * amp_h
                painter.drawLine(px, int(y_top), px, int(y_bot))

        if self._cue is None:
            return

        # Layer 3: Semi-transparent dark overlay + BIG Start/End trim handles
        start_x = self._ms_to_x(self._cue.start_time_ms)
        end_ms = self._cue.end_time_ms if self._cue.end_time_ms > 0 else dur
        end_x = self._ms_to_x(end_ms)
        shade = QColor(0, 0, 0, 155)
        if start_x > 0:
            painter.fillRect(0, 0, int(start_x), h, shade)
        if end_x < w:
            painter.fillRect(int(end_x), 0, int(w - end_x), h, shade)

        painter.setPen(QPen(QColor("#50C878"), 2.5))
        painter.drawLine(int(start_x), 0, int(start_x), h)
        painter.setPen(QPen(QColor("#FF3B30"), 2.5))
        painter.drawLine(int(end_x), 0, int(end_x), h)

        start_top, end_top = self.trim_handle_rects()
        start_bot = QRectF(start_top.left(), h - self.HANDLE_H, self.HANDLE_W, self.HANDLE_H)
        end_bot = QRectF(end_top.left(), h - self.HANDLE_H, self.HANDLE_W, self.HANDLE_H)

        for r in (start_top, start_bot):
            painter.fillRect(r, QColor("#50C878"))
            painter.setPen(QPen(QColor("#000000"), 1.5))
            painter.drawText(r, Qt.AlignCenter, "▶")
        for r in (end_top, end_bot):
            painter.fillRect(r, QColor("#FF3B30"))
            painter.setPen(QPen(QColor("#FFFFFF"), 1.5))
            painter.drawText(r, Qt.AlignCenter, "◀")

        # Layer 4: Vertical slice split markers (K dividers -> K+1 parts: S1..SK+1, vertically staggered)
        self._slice_flag_rects.clear()
        ordered_slices = sorted(self._cue.slices, key=lambda s: float(s.get("time_ms", 0)))
        if ordered_slices:
            s_ms = float(getattr(self._cue, "start_time_ms", 0) or 0)
            part_starts = [s_ms] + [float(sl.get("time_ms", 0)) for sl in ordered_slices]
            part_reps = [getattr(self._cue, "slice_head_repeat", 1)] + [sl.get("repeat", 1) for sl in ordered_slices]
            placed_rects: list[QRectF] = []
            for pidx, (p_start, rep) in enumerate(zip(part_starts, part_reps)):
                px = int(self._ms_to_x(p_start))
                rep_tag = "∞" if rep is None else ("skip" if rep == 0 else str(rep))
                col = QColor("#8B5CF6") if rep is None else (QColor("#78867E") if rep == 0 else QColor("#E5A00D"))
                if pidx > 0:
                    painter.setPen(QPen(col, 1.5, Qt.DashLine))
                    painter.drawLine(px, 0, px, h)
                fy = 24.0
                fx = max(4.0, float(px))
                flag_rect = QRectF(fx, fy, 62.0, 16.0)
                while any(flag_rect.adjusted(-2, -2, 2, 2).intersects(pr) for pr in placed_rects) and fy + 20.0 < h - 22.0:
                    fy += 20.0
                    flag_rect = QRectF(fx, fy, 62.0, 16.0)
                placed_rects.append(flag_rect)
                self._slice_flag_rects.append((pidx, flag_rect))
                painter.fillRect(flag_rect, QColor("#3A2A0A") if rep != 0 else QColor("#252B27"))
                painter.setPen(QPen(col, 1.0))
                painter.drawRect(flag_rect)
                painter.setPen(QPen(QColor("#E6ECE8"), 1))
                painter.drawText(flag_rect.adjusted(3, 0, -2, 0), Qt.AlignVCenter, f"S{pidx + 1} [{rep_tag}]")

        # Layer 5: Anti-aliased volume curve + dots + 60Hz playhead
        pts = sorted(self._cue.volume_points, key=lambda p: float(p.get("time_ms", 0)))
        if pts:
            path = QPainterPath()
            steps = max(40, w // 4)
            for i in range(steps + 1):
                ms = v_start + (i / steps) * v_span
                x = self._ms_to_x(ms)
                y = self._db_to_y(interpolate_volume_db(pts, ms))
                if i == 0:
                    path.moveTo(x, y)
                else:
                    path.lineTo(x, y)
            pen_color = QColor("#50C878") if self._edit_volume_mode else QColor(80, 200, 120, 140)
            painter.setPen(QPen(pen_color, 2))
            painter.drawPath(path)

            if self._edit_volume_mode:
                for p in pts:
                    dx = self._ms_to_x(float(p.get("time_ms", 0)))
                    dy = self._db_to_y(float(p.get("db_value", 0.0)))
                    painter.setBrush(QColor("#50C878"))
                    painter.setPen(QPen(QColor("#000000"), 1.5))
                    painter.drawEllipse(QPointF(dx, dy), 5.5, 5.5)
                    self._draw_dot_badge(
                        painter,
                        dx,
                        dy,
                        format_volume_dot_label(float(p.get("db_value", 0.0))),
                        QColor("#50C878"),
                        w,
                        h,
                    )

        # Layer 5b: Anti-aliased yellow panning curve + dots (-1.0 Left .. +1.0 Right)
        pan_pts = sorted(self._cue.pan_points, key=lambda p: float(p.get("time_ms", 0)))
        if pan_pts:
            pan_path = QPainterPath()
            steps = max(40, w // 4)
            for i in range(steps + 1):
                ms = v_start + (i / steps) * v_span
                x = self._ms_to_x(ms)
                y = self._pan_to_y(interpolate_pan(pan_pts, ms))
                if i == 0:
                    pan_path.moveTo(x, y)
                else:
                    pan_path.lineTo(x, y)
            pan_color = QColor("#FFD166") if self._edit_pan_mode else QColor(255, 209, 102, 130)
            painter.setPen(QPen(pan_color, 2, Qt.SolidLine if self._edit_pan_mode else Qt.DashDotLine))
            painter.drawPath(pan_path)

            if self._edit_pan_mode:
                for p in pan_pts:
                    dx = self._ms_to_x(float(p.get("time_ms", 0)))
                    dy = self._pan_to_y(float(p.get("pan", 0.0)))
                    painter.setBrush(QColor("#FFD166"))
                    painter.setPen(QPen(QColor("#000000"), 1.5))
                    painter.drawEllipse(QPointF(dx, dy), 5.5, 5.5)
                    self._draw_dot_badge(
                        painter,
                        dx,
                        dy,
                        format_pan_dot_label(float(p.get("pan", 0.0))),
                        QColor("#FFD166"),
                        w,
                        h,
                    )

        play_x = int(self._ms_to_x(self._playhead_ms))
        painter.setPen(QPen(QColor("#E6ECE8"), 2))
        painter.drawLine(play_x, 0, play_x, h)
        tri = QPolygonF([QPointF(play_x - 6, 0), QPointF(play_x + 6, 0), QPointF(play_x, 10)])
        painter.setBrush(QBrush(QColor("#E6ECE8")))
        painter.setPen(Qt.NoPen)
        painter.drawPolygon(tri)

        # MM:SS:MS playhead / effective duration overlay
        rate = max(0.1, float(getattr(self._cue, "playback_rate", 1.0) or 1.0))
        s_ms = float(getattr(self._cue, "start_time_ms", 0) or 0)
        e_ms = float(getattr(self._cue, "end_time_ms", 0) or dur)
        eff_dur = max(0.0, (e_ms - s_ms) / rate)
        cur_eff = max(0.0, (self._playhead_ms - s_ms) / rate)
        time_txt = f"{format_mm_ss_ms(cur_eff)} / {format_mm_ss_ms(eff_dur)}"
        fm = painter.fontMetrics()
        tw = fm.horizontalAdvance(time_txt) + 12
        painter.fillRect(6, 4, tw, 18, QColor(8, 12, 10, 200))
        painter.setPen(QPen(QColor("#86EFAC"), 1))
        painter.drawText(12, 17, time_txt)

    def _draw_dot_badge(
        self,
        painter: QPainter,
        dx: float,
        dy: float,
        text: str,
        accent: QColor,
        w: int,
        h: int,
    ) -> None:
        fm = painter.fontMetrics()
        bw = fm.horizontalAdvance(text) + 10
        bh = fm.height() + 4
        bx = dx + 8.0
        if bx + bw > w - 2:
            bx = dx - bw - 8.0
        bx = max(2.0, min(float(w - bw - 2), bx))
        by = dy - bh - 4.0
        if by < 2.0:
            by = dy + 8.0
        by = max(2.0, min(float(h - bh - 2), by))
        badge_rect = QRectF(bx, by, bw, bh)
        painter.setBrush(QColor(8, 12, 10, 215))
        painter.setPen(QPen(accent, 1.0))
        painter.drawRoundedRect(badge_rect, 3, 3)
        painter.setPen(QPen(accent, 1.0))
        painter.drawText(badge_rect, Qt.AlignCenter, text)

    def _hit_dot_index(self, pos: QPointF, pan: bool = False) -> int | None:
        if self._cue is None:
            return None
        pts = self._cue.pan_points if pan else self._cue.volume_points
        best_idx: int | None = None
        best_dist = 13.0
        for idx, pt in enumerate(pts):
            px = self._ms_to_x(float(pt.get("time_ms", 0)))
            py = self._pan_to_y(float(pt.get("pan", 0.0))) if pan else self._db_to_y(float(pt.get("db_value", 0.0)))
            d = math.hypot(pos.x() - px, pos.y() - py)
            if d <= best_dist:
                best_dist = d
                best_idx = idx
        return best_idx

    def _hit_trim_handle(self, pos: QPointF) -> str | None:
        if self._cue is None or self._edit_volume_mode or self._edit_pan_mode:
            # Trim/playhead handles are strictly unselectable while editing volume or panning dots
            return None
        dur = self._duration_ms()
        start_x = self._ms_to_x(self._cue.start_time_ms)
        end_x = self._ms_to_x(self._cue.end_time_ms if self._cue.end_time_ms > 0 else dur)
        start_top, end_top = self.trim_handle_rects()
        h = self.height()
        start_bot = QRectF(start_top.left(), h - self.HANDLE_H, self.HANDLE_W, self.HANDLE_H)
        end_bot = QRectF(end_top.left(), h - self.HANDLE_H, self.HANDLE_W, self.HANDLE_H)

        if start_top.contains(pos) or start_bot.contains(pos) or abs(pos.x() - start_x) <= self.TRIM_HIT_PX:
            return "start"
        if end_top.contains(pos) or end_bot.contains(pos) or abs(pos.x() - end_x) <= self.TRIM_HIT_PX:
            return "end"
        return None

    def _edit_slice_repeat_dialog(self, pidx: int) -> None:
        if self._cue is None:
            return
        ordered_slices = sorted(self._cue.slices, key=lambda s: float(s.get("time_ms", 0)))
        cur_rep = getattr(self._cue, "slice_head_repeat", 1) if pidx == 0 else ordered_slices[pidx - 1].get("repeat", 1)
        cur_str = "" if cur_rep is None else str(cur_rep)
        prompt = (
            f"Slice {pidx + 1} repeat: 0 = skip, 1 = play once, 2+ = loop N times, empty = loop until devamped"
            + (" ('del' to remove split):" if pidx > 0 else ":")
        )
        txt, ok = QInputDialog.getText(self, f"Slice {pidx + 1} Repeat Count", prompt, text=cur_str)
        if not ok:
            return
        val = txt.strip().lower()
        if pidx > 0 and val in ("del", "delete", "remove"):
            self._cue.slices.remove(ordered_slices[pidx - 1])
        else:
            new_rep: int | None = cur_rep
            if val == "":
                new_rep = None
            else:
                try:
                    new_rep = max(0, int(val))
                except ValueError:
                    pass
            if pidx == 0:
                self._cue.slice_head_repeat = new_rep
            else:
                ordered_slices[pidx - 1]["repeat"] = new_rep
        self.volume_points_changed.emit()
        self.update()

    def _hit_slice_flag(self, pos: QPointF) -> int | None:
        for pidx, rect in reversed(self._slice_flag_rects):
            if rect.adjusted(-3, -3, 3, 3).contains(pos):
                return pidx
        return None

    def _hit_slice_divider(self, pos: QPointF) -> int | None:
        if self._cue is None:
            return None
        ordered = sorted(self._cue.slices, key=lambda s: float(s.get("time_ms", 0)))
        for idx, sl in enumerate(ordered):
            sx = self._ms_to_x(float(sl.get("time_ms", 0)))
            if abs(pos.x() - sx) <= 6.0:
                return self._cue.slices.index(sl)
        return None

    def mouseDoubleClickEvent(self, event) -> None:
        if self._cue is None:
            return
        pidx = self._hit_slice_flag(event.position())
        if pidx is not None:
            self._edit_slice_repeat_dialog(pidx)
            return
        super().mouseDoubleClickEvent(event)

    def mousePressEvent(self, event) -> None:
        if self._cue is None:
            return
        pos = event.position()

        # Right-click slice flag -> Edit Repeat or Delete Slice menu
        if event.button() == Qt.RightButton and not self._edit_volume_mode and not self._edit_pan_mode:
            pidx = self._hit_slice_flag(pos)
            if pidx is not None:
                menu = QMenu(self)
                act_edit = menu.addAction(f"Edit Slice {pidx + 1} Repeat...")
                act_del = menu.addAction(f"Delete Slice {pidx + 1}") if pidx > 0 else None
                chosen = menu.exec(event.globalPosition().toPoint())
                if chosen == act_edit:
                    self._edit_slice_repeat_dialog(pidx)
                elif act_del is not None and chosen == act_del:
                    ordered = sorted(self._cue.slices, key=lambda s: float(s.get("time_ms", 0)))
                    if 0 <= pidx - 1 < len(ordered):
                        self._cue.slices.remove(ordered[pidx - 1])
                        self.volume_points_changed.emit()
                        self.update()
                return

        if event.button() == Qt.MiddleButton and self._zoom > 1.0:
            self._panning_wave = True
            self._pan_start_x = pos.x()
            self._pan_start_view_ms = self._view_start_ms
            self.setCursor(Qt.ClosedHandCursor)
            return

        if self._edit_volume_mode:
            idx = self._hit_dot_index(pos, pan=False)
            if idx is not None:
                if event.button() == Qt.RightButton:
                    if len(self._cue.volume_points) > 1:
                        self._cue.volume_points.pop(idx)
                    else:
                        # Single volume dot: right-click returns it home to unity (0.0 dB)
                        self._cue.volume_points[idx]["db_value"] = 0.0
                    self.volume_points_changed.emit()
                    self.update()
                    return
                self._drag_dot_idx = idx
                return

            if event.button() == Qt.LeftButton:
                new_pt = {
                    "time_ms": self._x_to_ms(pos.x()),
                    "db_value": self._y_to_db(pos.y()),
                    "curve": "s_curve",
                }
                self._cue.volume_points.append(new_pt)
                self._cue.volume_points.sort(key=lambda p: p["time_ms"])
                self._drag_dot_idx = self._cue.volume_points.index(new_pt)
                self.volume_points_changed.emit()
                self.update()
            return

        if self._edit_pan_mode:
            idx = self._hit_dot_index(pos, pan=True)
            if idx is not None:
                if event.button() == Qt.RightButton:
                    if len(self._cue.pan_points) > 1:
                        self._cue.pan_points.pop(idx)
                    else:
                        self._cue.pan_points[idx]["pan"] = 0.0
                    self.pan_points_changed.emit()
                    self.update()
                    return
                self._drag_pan_idx = idx
                return

            if event.button() == Qt.LeftButton:
                new_pt = {
                    "time_ms": self._x_to_ms(pos.x()),
                    "pan": self._y_to_pan(pos.y()),
                    "curve": "linear",
                }
                self._cue.pan_points.append(new_pt)
                self._cue.pan_points.sort(key=lambda p: p["time_ms"])
                self._drag_pan_idx = self._cue.pan_points.index(new_pt)
                self.pan_points_changed.emit()
                self.update()
            return

        trim_hit = self._hit_trim_handle(pos)
        if trim_hit is not None:
            self._drag_trim = trim_hit
            return

        if event.button() == Qt.LeftButton:
            sl_idx = self._hit_slice_divider(pos)
            if sl_idx is None:
                pidx = self._hit_slice_flag(pos)
                if pidx is not None and pidx > 0:
                    ordered = sorted(self._cue.slices, key=lambda s: float(s.get("time_ms", 0)))
                    if 0 <= pidx - 1 < len(ordered):
                        sl_idx = self._cue.slices.index(ordered[pidx - 1])
            if sl_idx is not None:
                self._drag_slice_idx = sl_idx
                return

        # Default mode: Scrub / seek playhead cleanly
        if event.button() == Qt.LeftButton:
            self._scrubbing = True
            ms = float(self._x_to_ms(pos.x()))
            self._playhead_ms = ms
            self.scrub_requested.emit(ms)
            self.update()

    def mouseMoveEvent(self, event) -> None:
        if self._cue is None:
            return
        pos = event.position()
        if self._panning_wave:
            v_start, v_end = self._view_window()
            v_span = max(1.0, v_end - v_start)
            dur = float(max(1, self._duration_ms()))
            dx = pos.x() - self._pan_start_x
            delta_ms = -(dx / max(1, self.width())) * v_span
            max_start = max(0.0, dur - v_span)
            self._view_start_ms = max(0.0, min(max_start, self._pan_start_view_ms + delta_ms))
            scroll_frac = (self._view_start_ms / max_start) if max_start > 1e-6 else 0.0
            self.zoom_changed.emit(self._zoom, scroll_frac)
            self.update()
            return
        if (
            self._drag_trim is None
            and self._drag_dot_idx is None
            and self._drag_pan_idx is None
            and not self._scrubbing
        ):
            if self._edit_volume_mode:
                dot = self._hit_dot_index(pos, pan=False)
                self.setCursor(Qt.OpenHandCursor if dot is not None else Qt.CrossCursor)
            elif self._edit_pan_mode:
                dot = self._hit_dot_index(pos, pan=True)
                self.setCursor(Qt.OpenHandCursor if dot is not None else Qt.CrossCursor)
            else:
                self.setCursor(Qt.SizeHorCursor if self._hit_trim_handle(pos) else Qt.ArrowCursor)

        ms = self._x_to_ms(pos.x())
        if self._drag_trim == "start":
            dur = self._duration_ms()
            max_start = (self._cue.end_time_ms if self._cue.end_time_ms > 0 else dur) - 50
            self._cue.start_time_ms = max(0, min(max_start, ms))
            self.trim_changed.emit(self._cue.start_time_ms, self._cue.end_time_ms)
            self.update()
        elif self._drag_trim == "end":
            self._cue.end_time_ms = max(self._cue.start_time_ms + 50, ms)
            self.trim_changed.emit(self._cue.start_time_ms, self._cue.end_time_ms)
            self.update()
        elif self._drag_dot_idx is not None and 0 <= self._drag_dot_idx < len(self._cue.volume_points):
            db = self._y_to_db(pos.y())
            self._cue.volume_points[self._drag_dot_idx]["time_ms"] = ms
            self._cue.volume_points[self._drag_dot_idx]["db_value"] = db
            self.volume_points_changed.emit()
            self.update()
        elif self._drag_pan_idx is not None and 0 <= self._drag_pan_idx < len(self._cue.pan_points):
            pan = self._y_to_pan(pos.y())
            self._cue.pan_points[self._drag_pan_idx]["time_ms"] = ms
            self._cue.pan_points[self._drag_pan_idx]["pan"] = pan
            self.pan_points_changed.emit()
            self.update()
        elif self._drag_slice_idx is not None and 0 <= self._drag_slice_idx < len(self._cue.slices):
            dur = self._duration_ms()
            s_ms = int(getattr(self._cue, "start_time_ms", 0) or 0)
            e_ms = int(getattr(self._cue, "end_time_ms", 0) or dur)
            self._cue.slices[self._drag_slice_idx]["time_ms"] = max(s_ms + 20, min(e_ms - 20, ms))
            self.volume_points_changed.emit()
            self.update()
        elif self._scrubbing:
            self._playhead_ms = float(ms)
            self.scrub_requested.emit(float(ms))
            self.update()

    def wheelEvent(self, event) -> None:
        if self._cue is None:
            return
        delta = event.angleDelta().y()
        if delta == 0:
            return
        anchor_ms = float(self._x_to_ms(event.position().x()))
        factor = 1.25 if delta > 0 else 0.8
        self.set_zoom(self._zoom * factor, anchor_ms=anchor_ms)

    def mouseReleaseEvent(self, event) -> None:
        if self._cue is not None:
            if self._drag_dot_idx is not None:
                self._cue.volume_points.sort(key=lambda p: float(p.get("time_ms", 0)))
            if self._drag_pan_idx is not None:
                self._cue.pan_points.sort(key=lambda p: float(p.get("time_ms", 0)))
        self._drag_dot_idx = None
        self._drag_pan_idx = None
        self._drag_slice_idx = None
        self._drag_trim = None
        self._scrubbing = False
        if self._panning_wave:
            self._panning_wave = False
            self.setCursor(Qt.ArrowCursor)


class AudioInspectorWidget(QWidget):
    """Tab 2: Waveform scrubber, loop count/infinite, compact Parametric EQ curve, and dialed FX."""

    cue_modified = Signal()

    def __init__(self, audio_engine: AudioEngine, parent=None) -> None:
        super().__init__(parent)
        self._audio = audio_engine
        self._seek_callback: Callable[[str, float], None] | None = None
        self._show: Show | None = None
        self._project_root: Path | None = None
        self._cue: AudioCue | VideoCue | None = None
        self._updating = False
        self._available_devices: list[tuple[str, str]] = discover_audio_output_devices()
        self._send_rows: dict[str, tuple[QPushButton, QSlider, QLabel]] = {}
        self._bus_device_combos: dict[str, QComboBox] = {}

        root = QHBoxLayout(self)
        root.setContentsMargins(6, 6, 6, 6)
        root.setSpacing(8)

        # Left (60%): Two compact control rows + zoomable WaveformWidget + horizontal zoom scrollbar
        left = QVBoxLayout()
        top_bar1 = QHBoxLayout()
        top_bar2 = QHBoxLayout()
        self.browse_btn = QPushButton("Load Audio...")
        self.bus_combo = QComboBox()
        self.bus_combo.setSizeAdjustPolicy(QComboBox.AdjustToContents)
        self.bus_combo.setMinimumWidth(110)
        self.bus_combo.setToolTip(
            "Primary output bus for this cue. Map buses to hardware outputs & per-bus send sliders in the 'Routing' tab."
        )
        self.rate_spin = QDoubleSpinBox()
        self.rate_spin.setRange(0.25, 4.0)
        self.rate_spin.setSingleStep(0.05)
        self.rate_spin.setValue(1.0)
        self.rate_spin.setSuffix("x")
        self.preserve_pitch_chk = self._make_toggle_btn("Preserve Pitch")

        self.loop_chk = self._make_toggle_btn("Loop")
        self.loop_inf_chk = self._make_toggle_btn("∞ Inf")
        self.loop_count_spin = QSpinBox()
        self.loop_count_spin.setRange(1, 99)
        self.loop_count_spin.setValue(1)
        self.loop_count_spin.setPrefix("x")
        self.loop_count_spin.setFixedWidth(56)
        self.loop_xfade_chk = self._make_toggle_btn(
            "Xfade", "Loop crossfade when Loop is ON; basic Fade In & Fade Out when Loop is OFF"
        )
        self.loop_xfade_spin = QSpinBox()
        self.loop_xfade_spin.setRange(10, 10000)
        self.loop_xfade_spin.setSingleStep(50)
        self.loop_xfade_spin.setValue(500)
        self.loop_xfade_spin.setSuffix(" ms")

        self.fade_in_edit = QLineEdit("0.00")
        self.fade_in_edit.setFixedWidth(58)
        self.fade_in_edit.setToolTip("Fade In duration (seconds)")
        self.fade_out_edit = QLineEdit("0.00")
        self.fade_out_edit.setFixedWidth(58)
        self.fade_out_edit.setToolTip("Fade Out duration (seconds)")

        self.edit_vol_chk = self._make_toggle_btn(
            "Vol Dots", "Unchecked: scrub. Checked: add/drag green #dB volume dots (trim handles locked)."
        )
        self.edit_pan_chk = self._make_toggle_btn(
            "Pan Dots", "Unchecked: scrub. Checked: add/drag yellow % pan dots (trim handles locked)."
        )
        self.add_slice_btn = QPushButton("+ Slice")
        self.zoom_out_btn = QPushButton("−")
        self.zoom_out_btn.setMaximumWidth(26)
        self.zoom_in_btn = QPushButton("+")
        self.zoom_in_btn.setMaximumWidth(26)
        self.zoom_fit_btn = QPushButton("Fit")
        self.zoom_lbl = QLabel("1.0x")

        for w in (
            self.browse_btn,
            QLabel("Speed:"),
            self.rate_spin,
            self.preserve_pitch_chk,
            self.zoom_out_btn,
            self.zoom_lbl,
            self.zoom_in_btn,
            self.zoom_fit_btn,
        ):
            top_bar1.addWidget(w)
        top_bar1.addStretch(1)

        for w in (
            self.loop_chk,
            self.loop_inf_chk,
            self.loop_count_spin,
            self.loop_xfade_chk,
            self.loop_xfade_spin,
            self.edit_vol_chk,
            self.edit_pan_chk,
            self.add_slice_btn,
        ):
            top_bar2.addWidget(w)
        top_bar2.addStretch(1)

        left.addLayout(top_bar1)
        left.addLayout(top_bar2)

        trim_bar = QHBoxLayout()
        trim_bar.setContentsMargins(0, 0, 0, 0)
        self.start_time_edit = QLineEdit("00:00:000")
        self.start_time_edit.setFixedWidth(90)
        self.start_time_edit.setToolTip("Trim Start Time (MM:SS:MS)")
        self.end_time_edit = QLineEdit("00:00:000")
        self.end_time_edit.setFixedWidth(90)
        self.end_time_edit.setToolTip("Trim End Time (MM:SS:MS)")
        trim_bar.addWidget(QLabel("Start:"))
        trim_bar.addWidget(self.start_time_edit)
        trim_bar.addWidget(QLabel("End:"))
        trim_bar.addWidget(self.end_time_edit)
        trim_bar.addSpacing(10)
        trim_bar.addWidget(QLabel("Fade in (s):"))
        trim_bar.addWidget(self.fade_in_edit)
        trim_bar.addWidget(QLabel("Fade out (s):"))
        trim_bar.addWidget(self.fade_out_edit)
        trim_bar.addStretch(1)
        left.addLayout(trim_bar)

        wave_row = QHBoxLayout()
        wave_row.setSpacing(4)
        gain_col = QVBoxLayout()
        gain_col.setContentsMargins(0, 0, 0, 0)
        gain_col.setSpacing(2)
        gain_hdr = QLabel("Gain")
        gain_hdr.setAlignment(Qt.AlignCenter)
        self.gain_slider = QSlider(Qt.Vertical)
        self.gain_slider.setRange(-55, 24)
        self.gain_slider.setSingleStep(1)
        self.gain_slider.setPageStep(3)
        self.gain_slider.setValue(0)
        self.gain_slider.setToolTip("Overall cue gain (-55 dB to +24 dB, right-click to reset to 0 dB)")
        self.gain_slider.setStyleSheet(
            "QSlider::groove:vertical { background: #1A241E; width: 6px; border-radius: 3px; }"
            "QSlider::handle:vertical { background: #50C878; border: 1px solid #86EFAC; height: 14px; margin: 0 -5px; border-radius: 3px; }"
            "QSlider::sub-page:vertical { background: #1A241E; }"
            "QSlider::add-page:vertical { background: #2D7A4C; }"
        )
        enable_right_click_reset(self.gain_slider, 0)
        self.gain_spin = QSpinBox()
        self.gain_spin.setRange(-55, 24)
        self.gain_spin.setSingleStep(1)
        self.gain_spin.setValue(0)
        self.gain_spin.setSuffix(" dB")
        self.gain_spin.setFixedWidth(62)
        self.gain_spin.setAlignment(Qt.AlignCenter)
        self.gain_spin.setStyleSheet(
            "QSpinBox::up-button { background: #50C878; border-radius: 2px; }"
            "QSpinBox::down-button { background: #2D7A4C; border-radius: 2px; }"
        )
        gain_col.addWidget(gain_hdr)
        gain_col.addWidget(self.gain_slider, 1, Qt.AlignHCenter)
        gain_col.addWidget(self.gain_spin)
        wave_row.addLayout(gain_col)

        self.waveform = WaveformWidget()
        wave_row.addWidget(self.waveform, 1)
        left.addLayout(wave_row, 1)
        self.zoom_scroll = QScrollBar(Qt.Horizontal)
        self.zoom_scroll.setRange(0, 0)
        self.zoom_scroll.setEnabled(False)
        left.addWidget(self.zoom_scroll)
        root.addLayout(left, 3)

        # Right (40%): Dedicated tab per audio effect (EQ w/ HPF+LPF | Pitch | Comp | Delay | Reverb)
        self.dsp_tabs = QTabWidget()

        # Tab 1: Interactive Parametric EQ + Band Width + integrated HPF / LPF
        eq_tab = QWidget()
        eq_l = QVBoxLayout(eq_tab)
        eq_l.setContentsMargins(4, 4, 4, 4)
        self.eq_widget = ParametricEQWidget()
        self.eq_widget.setToolTip(
            "Drag dots to adjust EQ/HPF/LPF | Double-click to toggle band | Scroll to adjust width | Right-click dot to reset to default"
        )
        eq_l.addWidget(self.eq_widget, 1)

        band_row = QHBoxLayout()
        self.eq_readout = QLabel("B1: 100 Hz | 0.0 dB | W: 60 Hz")
        self.eq_width_slider = QSlider(Qt.Horizontal)
        self.eq_width_slider.setRange(15, 4000)
        self.eq_width_slider.setValue(60)
        self.eq_width_slider.setToolTip("Right-click to reset width to the selected band's default")
        self.eq_width_slider.setContextMenuPolicy(Qt.CustomContextMenu)
        self.eq_width_slider.customContextMenuRequested.connect(self._reset_eq_width_default)
        band_row.addWidget(self.eq_readout, 1)
        band_row.addWidget(QLabel("Width:"))
        band_row.addWidget(self.eq_width_slider, 1)
        eq_l.addLayout(band_row)

        filt_row = QHBoxLayout()
        self.eq_enable_btn = self._make_toggle_btn("EQ On", "Master Enable / Bypass for 5-band Parametric EQ")
        self.eq_enable_btn.setChecked(True)
        self.hpf_chk = self._make_toggle_btn("HPF")
        self.hpf_freq_spin = QSpinBox()
        self.hpf_freq_spin.setRange(20, 2000)
        self.hpf_freq_spin.setSuffix(" Hz")
        self.hpf_freq_spin.setToolTip("Right-click to reset HPF frequency to default (150 Hz)")
        self.hpf_freq_spin.setContextMenuPolicy(Qt.CustomContextMenu)
        self.hpf_freq_spin.customContextMenuRequested.connect(
            lambda _p: self.hpf_freq_spin.setValue(int(default_audio_fx()["hpf"]["freq_hz"]))
        )
        self.lpf_chk = self._make_toggle_btn("LPF")
        self.lpf_freq_spin = QSpinBox()
        self.lpf_freq_spin.setRange(1000, 20000)
        self.lpf_freq_spin.setSingleStep(500)
        self.lpf_freq_spin.setSuffix(" Hz")
        self.lpf_freq_spin.setToolTip("Right-click to reset LPF frequency to default (6000 Hz)")
        self.lpf_freq_spin.setContextMenuPolicy(Qt.CustomContextMenu)
        self.lpf_freq_spin.customContextMenuRequested.connect(
            lambda _p: self.lpf_freq_spin.setValue(int(default_audio_fx()["lpf"]["freq_hz"]))
        )
        for w in (self.eq_enable_btn, self.hpf_chk, self.hpf_freq_spin, self.lpf_chk, self.lpf_freq_spin):
            filt_row.addWidget(w)
        filt_row.addStretch(1)
        eq_l.addLayout(filt_row)
        self.dsp_tabs.addTab(eq_tab, "EQ")

        # Tab 3: Pitch Shift
        pitch_tab = QWidget()
        pitch_form = QFormLayout(pitch_tab)
        self.pitch_slider = self._make_slider(-120, 120, 0)  # tenths of semitone
        self.pitch_lbl = QLabel("0.0 st")
        self.pitch_reset_btn = QPushButton("Reset 0.0 st")
        self.pitch_reset_btn.clicked.connect(lambda: self.pitch_slider.setValue(0))
        pitch_form.addRow("Pitch Shift:", self._pair(self.pitch_slider, self.pitch_lbl))
        pitch_form.addRow("", self.pitch_reset_btn)
        self.dsp_tabs.addTab(pitch_tab, "Pitch")

        # Tab 4: Adobe Audition-style Peak Limiter + Visual Transfer Curve + Attack / Makeup / Ceiling
        comp_tab = QWidget()
        comp_l = QVBoxLayout(comp_tab)
        comp_l.setContentsMargins(4, 4, 4, 4)
        self.comp_curve = DynamicsCurveWidget()
        comp_l.addWidget(self.comp_curve, 1)
        comp_form = QFormLayout()
        comp_form.setContentsMargins(2, 2, 2, 2)
        self.comp_chk = self._make_toggle_btn("Enable True Peak Limiter")
        self.comp_ceiling_slider = self._make_slider(-800, 0, -3)  # tenths of dB -> -80.0..0.0 dB
        self.comp_ceiling_lbl = QLabel("-0.3 dB")
        self.comp_makeup_slider = self._make_slider(0, 24, 0)
        self.comp_makeup_lbl = QLabel("+0 dB")
        comp_form.addRow(self.comp_chk)
        comp_form.addRow("Max Amplitude:", self._pair(self.comp_ceiling_slider, self.comp_ceiling_lbl))
        comp_form.addRow("Input Boost:", self._pair(self.comp_makeup_slider, self.comp_makeup_lbl))
        comp_l.addLayout(comp_form)
        self.dsp_tabs.addTab(comp_tab, "Comp")

        # Tab 5: Delay / Echo
        delay_tab = QWidget()
        delay_form = QFormLayout(delay_tab)
        self.delay_chk = self._make_toggle_btn("Enable Delay / Echo")
        self.delay_ms_slider = self._make_slider(10, 2000, 250)
        self.delay_ms_lbl = QLabel("250 ms")
        self.delay_fb_slider = self._make_slider(0, 95, 30)
        self.delay_fb_lbl = QLabel("30%")
        self.delay_mix_slider = self._make_slider(0, 100, 20)
        self.delay_mix_lbl = QLabel("20%")
        delay_form.addRow(self.delay_chk)
        delay_form.addRow("Delay Time:", self._pair(self.delay_ms_slider, self.delay_ms_lbl))
        delay_form.addRow("Feedback:", self._pair(self.delay_fb_slider, self.delay_fb_lbl))
        delay_form.addRow("Wet Mix:", self._pair(self.delay_mix_slider, self.delay_mix_lbl))
        self.dsp_tabs.addTab(delay_tab, "Delay")

        # Tab 6: Reverb
        rev_tab = QWidget()
        rev_form = QFormLayout(rev_tab)
        self.reverb_chk = self._make_toggle_btn("Enable Reverb")
        self.rev_room_slider = self._make_slider(0, 100, 50)
        self.rev_room_lbl = QLabel("50%")
        self.rev_damp_slider = self._make_slider(0, 100, 50)
        self.rev_damp_lbl = QLabel("50%")
        self.rev_wet_slider = self._make_slider(0, 100, 30)
        self.rev_wet_lbl = QLabel("30%")
        rev_form.addRow(self.reverb_chk)
        rev_form.addRow("Room Size:", self._pair(self.rev_room_slider, self.rev_room_lbl))
        rev_form.addRow("Damping:", self._pair(self.rev_damp_slider, self.rev_damp_lbl))
        rev_form.addRow("Wet / Dry:", self._pair(self.rev_wet_slider, self.rev_wet_lbl))
        self.dsp_tabs.addTab(rev_tab, "Reverb")

        # Tab 7: Mix Sends & Output Device Patching / Routing
        routing_scroll = QScrollArea()
        routing_scroll.setWidgetResizable(True)
        routing_scroll.setMinimumWidth(240)
        routing_inner = QWidget()
        routing_main = QVBoxLayout(routing_inner)
        routing_main.setContentsMargins(6, 6, 6, 6)
        routing_main.setSpacing(6)

        self.sends_group = QGroupBox("Cue Mix Sends (Post-FX)")
        self.sends_layout = QVBoxLayout(self.sends_group)
        self.sends_layout.setContentsMargins(6, 6, 6, 6)
        self.sends_layout.setSpacing(4)
        routing_main.addWidget(self.sends_group)

        self.routing_group = QGroupBox("Output Device Patching")
        routing_box_l = QVBoxLayout(self.routing_group)
        routing_box_l.setContentsMargins(6, 6, 6, 6)
        routing_box_l.setSpacing(4)
        routing_btns = QHBoxLayout()
        self.scan_devices_btn = QPushButton("Scan Devices")
        self.add_bus_btn = QPushButton("+ Bus")
        routing_btns.addWidget(self.scan_devices_btn)
        routing_btns.addWidget(self.add_bus_btn)
        routing_btns.addStretch(1)
        routing_box_l.addLayout(routing_btns)

        self.routing_layout = QFormLayout()
        self.routing_layout.setContentsMargins(2, 2, 2, 2)
        routing_box_l.addLayout(self.routing_layout)
        routing_main.addWidget(self.routing_group)
        routing_main.addStretch(1)
        routing_scroll.setWidget(routing_inner)
        self.dsp_tabs.addTab(routing_scroll, "Routing")

        root.addWidget(self.dsp_tabs, 2)

        # Wire signals
        self.browse_btn.clicked.connect(self._browse_file)
        self.bus_combo.currentTextChanged.connect(self._apply_settings)
        self.rate_spin.valueChanged.connect(self._apply_settings)
        self.preserve_pitch_chk.toggled.connect(self._apply_settings)
        self.loop_chk.toggled.connect(self._apply_settings)
        self.loop_inf_chk.toggled.connect(self._apply_settings)
        self.loop_count_spin.valueChanged.connect(self._apply_settings)
        self.loop_xfade_chk.toggled.connect(self._on_xfade_toggled)
        self.loop_xfade_spin.valueChanged.connect(self._on_xfade_spin_changed)
        self.fade_in_edit.editingFinished.connect(self._apply_settings)
        self.fade_out_edit.editingFinished.connect(self._apply_settings)
        self.gain_slider.valueChanged.connect(self._on_gain_slider_changed)
        self.gain_spin.valueChanged.connect(self._on_gain_spin_changed)
        self.edit_vol_chk.toggled.connect(self._on_edit_vol_toggled)
        self.edit_pan_chk.toggled.connect(self._on_edit_pan_toggled)
        self.add_slice_btn.clicked.connect(self._add_slice_at_playhead)

        self.waveform.volume_points_changed.connect(self._on_volume_edited)
        self.waveform.pan_points_changed.connect(self._on_pan_edited)
        self.waveform.trim_changed.connect(self._on_waveform_trim_changed)
        self.start_time_edit.editingFinished.connect(self._on_trim_text_edited)
        self.end_time_edit.editingFinished.connect(self._on_trim_text_edited)
        self.waveform.scrub_requested.connect(self._on_scrub_requested)
        self.waveform.zoom_changed.connect(self._on_waveform_zoom_changed)
        self.zoom_in_btn.clicked.connect(lambda: self.waveform.set_zoom(self.waveform._zoom * 1.5))
        self.zoom_out_btn.clicked.connect(lambda: self.waveform.set_zoom(self.waveform._zoom / 1.5))
        self.zoom_fit_btn.clicked.connect(lambda: self.waveform.set_zoom(1.0))
        self.zoom_scroll.valueChanged.connect(
            lambda v: self.waveform.set_view_offset_frac(v / max(1, self.zoom_scroll.maximum()))
        )

        self.scan_devices_btn.clicked.connect(self._scan_output_devices)
        self.add_bus_btn.clicked.connect(self._add_audio_bus)

        self.eq_widget.eq_changed.connect(self._on_eq_changed)
        self.eq_width_slider.valueChanged.connect(self._on_eq_width_slider)
        self.comp_curve.dynamics_changed.connect(self._on_dynamics_curve_dragged)

        for w in (self.eq_enable_btn, self.hpf_chk, self.lpf_chk, self.comp_chk, self.delay_chk, self.reverb_chk):
            w.toggled.connect(self._apply_settings)
        for sp in (self.hpf_freq_spin, self.lpf_freq_spin):
            sp.valueChanged.connect(self._apply_settings)
        for sl in (
            self.pitch_slider,
            self.comp_ceiling_slider,
            self.comp_makeup_slider,
            self.delay_ms_slider,
            self.delay_fb_slider,
            self.delay_mix_slider,
            self.rev_room_slider,
            self.rev_damp_slider,
            self.rev_wet_slider,
        ):
            sl.valueChanged.connect(self._apply_settings)

    def _make_toggle_btn(self, text: str, tooltip: str = "") -> QPushButton:
        btn = QPushButton(text)
        btn.setCheckable(True)
        btn.setStyleSheet(
            "QPushButton { background-color: #161E19; color: #9EB3A6; border: 1px solid #2B3B31; "
            "border-radius: 4px; padding: 3px 8px; } "
            "QPushButton:checked { background-color: #1E5631; color: #FFFFFF; "
            "border: 1px solid #50C878; font-weight: 700; }"
        )
        if tooltip:
            btn.setToolTip(tooltip)
        return btn

    def _on_waveform_zoom_changed(self, zoom: float, scroll_frac: float) -> None:
        self.zoom_lbl.setText(f"{zoom:.1f}x")
        self.zoom_scroll.blockSignals(True)
        if zoom <= 1.01:
            self.zoom_scroll.setRange(0, 0)
            self.zoom_scroll.setEnabled(False)
        else:
            self.zoom_scroll.setEnabled(True)
            self.zoom_scroll.setRange(0, 1000)
            self.zoom_scroll.setValue(int(round(scroll_frac * 1000)))
        self.zoom_scroll.blockSignals(False)

    @property
    def current_cue(self) -> AudioCue | VideoCue | None:
        return self._cue

    def _make_slider(self, lo: int, hi: int, val: int) -> QSlider:
        s = QSlider(Qt.Horizontal)
        s.setRange(lo, hi)
        s.setValue(val)
        return enable_right_click_reset(s, val)

    def _pair(self, slider: QSlider, lbl: QLabel) -> QWidget:
        w = QWidget()
        l = QHBoxLayout(w)
        l.setContentsMargins(0, 0, 0, 0)
        lbl.setMinimumWidth(52)
        l.addWidget(slider, 1)
        l.addWidget(lbl)
        return w

    def bind_show(self, show: Show, project_root: Path | None = None) -> None:
        self._show = show
        self._project_root = project_root
        self._refresh_bus_combo()
        self._rebuild_sends_and_routing_ui()

    def _refresh_bus_combo(self) -> None:
        if self._show is None:
            return
        cur = self._cue.output_bus if self._cue else self.bus_combo.currentText()
        self.bus_combo.blockSignals(True)
        self.bus_combo.clear()
        self.bus_combo.addItems(list(self._show.settings.audio_buses.keys()))
        idx = self.bus_combo.findText(cur)
        if idx >= 0:
            self.bus_combo.setCurrentIndex(idx)
        self.bus_combo.blockSignals(False)

    def _clear_layout(self, layout) -> None:
        while layout.count():
            item = layout.takeAt(0)
            if item.widget() is not None:
                item.widget().deleteLater()
            elif item.layout() is not None:
                self._clear_layout(item.layout())

    def _scan_output_devices(self) -> None:
        self._available_devices = discover_audio_output_devices()
        self._rebuild_sends_and_routing_ui()

    def _add_audio_bus(self) -> None:
        if self._show is None:
            return
        name, ok = QInputDialog.getText(self, "Add Audio Output Bus", "Bus / Aux / Mixer Name:")
        bus_name = name.strip()
        if not ok or not bus_name:
            return
        if bus_name in self._show.settings.audio_buses:
            QMessageBox.warning(self, "Duplicate Bus", f"Bus '{bus_name}' already exists.")
            return
        self._show.settings.audio_buses[bus_name] = "default"
        self._refresh_bus_combo()
        self._rebuild_sends_and_routing_ui()
        self.cue_modified.emit()

    def _remove_audio_bus(self, bus_name: str | None = None) -> None:
        if self._show is None or len(self._show.settings.audio_buses) <= 1:
            return
        target = (bus_name or "").strip()
        if not target or target == "Main L/R" or target not in self._show.settings.audio_buses:
            return
        ans = QMessageBox.question(
            self,
            "Remove Audio Bus",
            f"Remove audio bus '{target}'?",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.Yes,
        )
        if ans != QMessageBox.Yes:
            return
        del self._show.settings.audio_buses[target]
        if self._cue:
            self._cue.mix_sends = [s for s in self._cue.mix_sends if s.get("bus") != target]
            if self._cue.output_bus == target:
                self._cue.output_bus = "Main L/R"
        self._refresh_bus_combo()
        self._rebuild_sends_and_routing_ui()
        self.cue_modified.emit()

    def _rebuild_sends_and_routing_ui(self) -> None:
        self._clear_layout(self.sends_layout)
        self._clear_layout(self.routing_layout)
        self._send_rows.clear()
        self._bus_device_combos.clear()
        if self._show is None:
            return

        # 1. Per-cue Mix Sends sliders (includes Main L/R + all extra buses so any output can be muted/adjusted)
        is_audio = isinstance(self._cue, MediaCue)
        sends_by_bus = {str(s.get("bus", "")): s for s in (self._cue.mix_sends if is_audio else [])}
        primary_bus = self._cue.output_bus if is_audio else "Main L/R"
        send_buses = list(self._show.settings.audio_buses.keys())
        for bname in send_buses:
            default_entry = (
                {"bus": bname, "enabled": True, "gain_db": 0.0}
                if bname == primary_bus
                else {"bus": bname, "enabled": False, "gain_db": -6.0}
            )
            entry = sends_by_bus.get(bname, default_entry)
            row = QHBoxLayout()
            chk = self._make_toggle_btn(bname)
            chk.setChecked(bool(entry.get("enabled", bname == primary_bus)))
            chk.setEnabled(is_audio)
            slider = self._make_slider(-60, 12, int(round(float(entry.get("gain_db", 0.0 if bname == primary_bus else -6.0)))))
            slider.setEnabled(is_audio)
            lbl = QLabel(f"{slider.value():+d} dB")
            lbl.setMinimumWidth(46)
            row.addWidget(chk)
            row.addWidget(slider, 1)
            row.addWidget(lbl)
            self.sends_layout.addLayout(row)
            self._send_rows[bname] = (chk, slider, lbl)
            chk.toggled.connect(self._on_send_changed)
            slider.valueChanged.connect(self._on_send_changed)

        # 2. Output Device Patching (maps each Bus -> discovered PipeWire/USB/Mixer hardware sink)
        dev_ids = {d[0] for d in self._available_devices}
        for bname, assigned_dev in self._show.settings.audio_buses.items():
            combo = QComboBox()
            combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
            combo.setMinimumContentsLength(22)
            combo.setMinimumWidth(180)
            for dev_id, label in self._available_devices:
                combo.addItem(label, dev_id)
            if assigned_dev and assigned_dev not in dev_ids:
                combo.addItem(f"{assigned_dev} (Saved)", assigned_dev)
            idx = combo.findData(assigned_dev or "default")
            if idx >= 0:
                combo.setCurrentIndex(idx)
            combo.currentIndexChanged.connect(
                lambda _i, bn=bname, cb=combo: self._on_bus_device_changed(bn, str(cb.currentData() or "default"))
            )
            self._bus_device_combos[bname] = combo
            delay_cfg = (self._show.settings.audio_bus_delays or {}).get(bname) or {}
            delay_chk = self._make_toggle_btn(
                "Delay", "Enable per-output delay compensation (e.g. to sync wired speakers with Bluetooth latency)"
            )
            delay_chk.setChecked(bool(delay_cfg.get("enabled", False)))
            delay_spin = QSpinBox()
            delay_spin.setRange(0, 1000)
            delay_spin.setSingleStep(10)
            delay_spin.setValue(int(delay_cfg.get("delay_ms", 0) or 0))
            delay_spin.setSuffix(" ms")
            delay_spin.setFixedWidth(74)
            delay_chk.toggled.connect(
                lambda chk, bn=bname, sp=delay_spin: self._on_bus_delay_changed(bn, chk, sp.value())
            )

            def _on_spin_changed(val: int, bn: str = bname, ck: QPushButton = delay_chk) -> None:
                if val > 0 and not ck.isChecked():
                    ck.blockSignals(True)
                    ck.setChecked(True)
                    ck.blockSignals(False)
                self._on_bus_delay_changed(bn, ck.isChecked(), val)

            delay_spin.valueChanged.connect(_on_spin_changed)

            row_w = QWidget()
            row_l = QHBoxLayout(row_w)
            row_l.setContentsMargins(0, 0, 0, 0)
            row_l.setSpacing(4)
            row_l.addWidget(combo, 1)
            row_l.addWidget(delay_chk)
            row_l.addWidget(delay_spin)
            if bname != "Main L/R":
                rm_btn = QPushButton("×")
                rm_btn.setFixedWidth(24)
                rm_btn.setToolTip(f"Remove bus '{bname}'")
                rm_btn.clicked.connect(lambda _chk=False, bn=bname: self._remove_audio_bus(bn))
                row_l.addWidget(rm_btn)
            self.routing_layout.addRow(f"{bname}:", row_w)

    def _on_send_changed(self) -> None:
        if self._updating or self._cue is None:
            return
        prev_enabled = {
            str(s.get("bus", "")): bool(s.get("enabled", False))
            for s in (self._cue.mix_sends or [])
        }
        new_sends: list[dict[str, Any]] = []
        topology_changed = False
        for bname, (chk, slider, lbl) in self._send_rows.items():
            db_val = slider.value()
            lbl.setText(f"{db_val:+d} dB")
            is_en = chk.isChecked()
            if bname not in prev_enabled or prev_enabled[bname] != is_en:
                topology_changed = True
            new_sends.append(
                {
                    "bus": bname,
                    "enabled": is_en,
                    "gain_db": float(db_val),
                }
            )
        self._cue.mix_sends = new_sends
        if topology_changed:
            if not self._audio.hot_swap_cue(self._cue):
                self._audio.update_live_sends(self._cue.id)
        else:
            self._audio.update_live_sends(self._cue.id)
        self.cue_modified.emit()

    def _on_bus_device_changed(self, bus_name: str, device_id: str) -> None:
        if self._updating or self._show is None:
            return
        self._show.settings.audio_buses[bus_name] = device_id or "default"
        if isinstance(self._cue, AudioCue):
            self._audio.hot_swap_cue(self._cue)
        self.cue_modified.emit()

    def _on_bus_delay_changed(self, bus_name: str, enabled: bool, delay_ms: int) -> None:
        if self._updating or self._show is None:
            return
        self._show.settings.audio_bus_delays[bus_name] = {
            "enabled": bool(enabled),
            "delay_ms": max(0, int(delay_ms)),
        }
        if isinstance(self._cue, AudioCue):
            self._audio.update_live_bus_delays(self._cue.id)
        self.cue_modified.emit()

    def bind_cue(self, cue: AudioCue | VideoCue | None) -> None:
        self._cue = cue
        self._updating = True
        try:
            if cue is None:
                self.waveform.set_cue(None, None)
                self.eq_widget.set_fx(None)
                return
            is_audio = isinstance(cue, MediaCue)
            self.dsp_tabs.setEnabled(is_audio)
            self.bus_combo.setEnabled(is_audio)
            self.browse_btn.setEnabled(is_audio)

            if is_audio:
                idx = self.bus_combo.findText(cue.output_bus)
                if idx >= 0:
                    self.bus_combo.setCurrentIndex(idx)
            self.rate_spin.setValue(cue.playback_rate)
            self.preserve_pitch_chk.setChecked(cue.preserve_pitch)
            g_db = int(round(float(getattr(cue, "gain_db", 0.0))))
            self.gain_slider.setValue(max(-55, min(24, g_db)))
            self.gain_spin.setValue(max(-55, min(24, g_db)))
            self.fade_in_edit.setText(f"{max(0, int(getattr(cue, 'fade_in_ms', 0))) / 1000.0:.2f}")
            self.fade_out_edit.setText(f"{max(0, int(getattr(cue, 'fade_out_ms', 0))) / 1000.0:.2f}")
            self.start_time_edit.setText(format_mm_ss_ms(cue.start_time_ms))
            eff_end = cue.end_time_ms if cue.end_time_ms > 0 else cue.duration_ms
            self.end_time_edit.setText(format_mm_ss_ms(eff_end))
            self.loop_chk.setChecked(cue.loop_enabled)
            is_inf = cue.loop_count < 0
            self.loop_inf_chk.setChecked(is_inf)
            self.loop_count_spin.setValue(1 if is_inf or cue.loop_count < 1 else cue.loop_count)
            self.loop_count_spin.setEnabled(cue.loop_enabled and not is_inf)
            self.loop_inf_chk.setEnabled(cue.loop_enabled)
            self.loop_xfade_chk.setChecked(bool(cue.loop_crossfade_enabled))
            self.loop_xfade_spin.setValue(max(10, int(cue.loop_crossfade_ms or 500)))
            self.loop_xfade_chk.setEnabled(True)
            self.loop_xfade_spin.setEnabled(bool(cue.loop_crossfade_enabled))

            if is_audio:
                fx = cue.fx or {}
                self.eq_enable_btn.setChecked(bool(fx.get("eq_enabled", True)))
                self.eq_widget.set_fx(fx)
                self._sync_eq_readout()

                hpf = fx.get("hpf") or {}
                self.hpf_chk.setChecked(bool(hpf.get("enabled", False)))
                self.hpf_freq_spin.setValue(int(round(float(hpf.get("freq_hz", 35.0)))))
                lpf = fx.get("lpf") or {}
                self.lpf_chk.setChecked(bool(lpf.get("enabled", False)))
                self.lpf_freq_spin.setValue(int(round(float(lpf.get("freq_hz", 20000.0)))))

                pitch_st = float(fx.get("pitch_semitones", 0.0))
                self.pitch_slider.setValue(int(round(pitch_st * 10)))
                self.pitch_lbl.setText(f"{pitch_st:+.1f} st")

                comp = fx.get("compressor") or {}
                self.comp_curve.set_comp(comp)
                self.comp_chk.setChecked(bool(comp.get("enabled", False)))
                ceil_db = float(comp.get("ceiling_db", -0.3))
                makeup = int(round(float(comp.get("makeup_db", 0.0))))
                self.comp_ceiling_slider.setValue(int(round(ceil_db * 10)))
                self.comp_ceiling_lbl.setText(f"{ceil_db:.1f} dB")
                self.comp_makeup_slider.setValue(makeup)
                self.comp_makeup_lbl.setText(f"+{makeup} dB")

                delay = fx.get("delay") or {}
                self.delay_chk.setChecked(bool(delay.get("enabled", False)))
                d_ms = int(round(float(delay.get("delay_ms", 250))))
                d_fb = int(round(float(delay.get("feedback", 0.3)) * 100))
                d_mix = int(round(float(delay.get("mix", 0.2)) * 100))
                self.delay_ms_slider.setValue(d_ms)
                self.delay_ms_lbl.setText(f"{d_ms} ms")
                self.delay_fb_slider.setValue(d_fb)
                self.delay_fb_lbl.setText(f"{d_fb}%")
                self.delay_mix_slider.setValue(d_mix)
                self.delay_mix_lbl.setText(f"{d_mix}%")

                rev = fx.get("reverb") or {}
                self.reverb_chk.setChecked(bool(rev.get("enabled", False)))
                r_room = int(round(float(rev.get("room_size", 0.5)) * 100))
                r_damp = int(round(float(rev.get("damping", 0.5)) * 100))
                r_wet = int(round(float(rev.get("wet_dry", 0.3)) * 100))
                self.rev_room_slider.setValue(r_room)
                self.rev_room_lbl.setText(f"{r_room}%")
                self.rev_damp_slider.setValue(r_damp)
                self.rev_damp_lbl.setText(f"{r_damp}%")
                self.rev_wet_slider.setValue(r_wet)
                self.rev_wet_lbl.setText(f"{r_wet}%")
            else:
                self.eq_widget.set_fx(None)
                self.comp_curve.set_comp(None)

            self.waveform.set_cue(cue, None)
            self._rebuild_sends_and_routing_ui()
            resolved = resolve_media_path(cue.file_path, self._project_root)
            if resolved and resolved.exists():
                extract_peaks_async(
                    resolved,
                    callback=lambda wf, c=cue: self._on_peaks_ready(c, wf),
                    project_root=self._project_root,
                )
        finally:
            self._updating = False

    def _on_peaks_ready(self, cue: AudioCue, wf: WaveformData) -> None:
        if self._cue is cue:
            if cue.duration_ms == 0 and wf.duration_ms > 0:
                cue.duration_ms = wf.duration_ms
                cue.end_time_ms = wf.duration_ms
            self.waveform.set_waveform(wf)

    def _browse_file(self) -> None:
        if self._cue is None:
            return
        path, _ = QFileDialog.getOpenFileName(
            self, "Select Audio File", "", "Audio (*.wav *.mp3 *.flac *.ogg *.m4a *.aac)"
        )
        if path:
            if self._project_root:
                self._cue.file_path = make_relative_media_path(path, self._project_root)
            else:
                self._cue.file_path = path
            self._cue.name = Path(path).stem
            self.bind_cue(self._cue)
            self.cue_modified.emit()

    def set_seek_callback(self, cb: Callable[[str, float], None] | None) -> None:
        self._seek_callback = cb

    def _add_slice_at_playhead(self) -> None:
        if self._cue is None:
            return
        ms = int(self.waveform._playhead_ms)
        self._cue.slices.append({"time_ms": ms, "label": f"S{len(self._cue.slices) + 1}", "repeat": 1})
        self.waveform.update()
        self.cue_modified.emit()

    def _on_waveform_trim_changed(self, s_ms: int, e_ms: int) -> None:
        self._updating = True
        try:
            self.start_time_edit.setText(format_mm_ss_ms(s_ms))
            self.end_time_edit.setText(format_mm_ss_ms(e_ms))
        finally:
            self._updating = False
        self.cue_modified.emit()

    def _on_trim_text_edited(self) -> None:
        if self._updating or self._cue is None:
            return
        dur = max(50, int(self._cue.duration_ms or self.waveform._duration_ms()))
        s_val = parse_mm_ss_ms(self.start_time_edit.text())
        e_val = parse_mm_ss_ms(self.end_time_edit.text())
        cur_end = self._cue.end_time_ms if self._cue.end_time_ms > 0 else dur
        new_s = max(0, min(dur - 50, s_val if s_val is not None else self._cue.start_time_ms))
        new_e = max(new_s + 50, min(dur, e_val if e_val is not None else cur_end))
        self._cue.start_time_ms = new_s
        self._cue.end_time_ms = new_e
        self._updating = True
        try:
            self.start_time_edit.setText(format_mm_ss_ms(new_s))
            self.end_time_edit.setText(format_mm_ss_ms(new_e))
        finally:
            self._updating = False
        self.waveform.update()
        self.cue_modified.emit()

    def _on_scrub_requested(self, pos_ms: float) -> None:
        if self._cue:
            if self._seek_callback is not None:
                self._seek_callback(self._cue.id, pos_ms)
            else:
                self._audio.seek_ms(self._cue.id, pos_ms)

    def _on_edit_vol_toggled(self, checked: bool) -> None:
        if checked and self.edit_pan_chk.isChecked():
            self.edit_pan_chk.setChecked(False)
        self.waveform.set_edit_volume_mode(checked)

    def _on_edit_pan_toggled(self, checked: bool) -> None:
        if checked and self.edit_vol_chk.isChecked():
            self.edit_vol_chk.setChecked(False)
        self.waveform.set_edit_pan_mode(checked)

    def _on_volume_edited(self) -> None:
        if self._cue:
            self._audio.update_live_envelope(self._cue.id)
            self.cue_modified.emit()

    def _on_pan_edited(self) -> None:
        if self._cue:
            self._audio.update_live_envelope(self._cue.id)
            self.cue_modified.emit()

    def _sync_eq_readout(self) -> None:
        if self._cue is None:
            return
        bands = (self._cue.fx or {}).get("eq_bands") or []
        idx = self.eq_widget.selected_band
        if 0 <= idx < len(bands):
            b = bands[idx]
            f = float(b.get("freq_hz", 1000.0))
            g = float(b.get("gain_db", 0.0))
            bw = float(b.get("bandwidth_hz", 200.0))
            self.eq_readout.setText(f"B{idx + 1}: {f:.0f} Hz | {g:+.1f} dB | W: {bw:.0f} Hz")
            self.eq_width_slider.blockSignals(True)
            self.eq_width_slider.setValue(int(round(max(15, min(4000, bw)))))
            self.eq_width_slider.blockSignals(False)

    def _on_dynamics_curve_dragged(self) -> None:
        if not isinstance(self._cue, MediaCue):
            return
        comp = (self._cue.fx or {}).get("compressor") or {}
        self._updating = True
        try:
            self.comp_chk.setChecked(bool(comp.get("enabled", True)))
            ceil_db = float(comp.get("ceiling_db", -0.3))
            makeup = int(round(float(comp.get("makeup_db", 0.0))))
            self.comp_ceiling_slider.setValue(int(round(ceil_db * 10)))
            self.comp_ceiling_lbl.setText(f"{ceil_db:.1f} dB")
            self.comp_makeup_slider.setValue(makeup)
            self.comp_makeup_lbl.setText(f"+{makeup} dB")
        finally:
            self._updating = False
        self._audio.update_live_dsp(self._cue.id)
        self.cue_modified.emit()

    def _on_gain_slider_changed(self, val: int) -> None:
        if self._updating or self._cue is None:
            return
        self._updating = True
        try:
            self.gain_spin.setValue(val)
        finally:
            self._updating = False
        self._cue.gain_db = float(val)
        self._audio.update_live_gain(self._cue.id)
        self.cue_modified.emit()

    def _on_gain_spin_changed(self, val: int) -> None:
        if self._updating or self._cue is None:
            return
        self._updating = True
        try:
            self.gain_slider.setValue(val)
        finally:
            self._updating = False
        self._cue.gain_db = float(val)
        self._audio.update_live_gain(self._cue.id)
        self.cue_modified.emit()

    def _on_xfade_toggled(self, checked: bool) -> None:
        if self._updating or self._cue is None:
            return
        if not self.loop_chk.isChecked():
            ms = self.loop_xfade_spin.value() if checked else 0
            self._updating = True
            try:
                self.fade_in_edit.setText(f"{ms / 1000.0:.2f}")
                self.fade_out_edit.setText(f"{ms / 1000.0:.2f}")
            finally:
                self._updating = False
        self._apply_settings()

    def _on_xfade_spin_changed(self, val: int) -> None:
        if self._updating or self._cue is None:
            return
        if not self.loop_chk.isChecked() and self.loop_xfade_chk.isChecked():
            self._updating = True
            try:
                self.fade_in_edit.setText(f"{val / 1000.0:.2f}")
                self.fade_out_edit.setText(f"{val / 1000.0:.2f}")
            finally:
                self._updating = False
        self._apply_settings()

    def _on_eq_changed(self) -> None:
        if self._cue is None:
            return
        if isinstance(self._cue, MediaCue):
            fx = self._cue.fx or {}
            self._updating = True
            try:
                self.eq_enable_btn.setChecked(bool(fx.get("eq_enabled", True)))
                self.hpf_freq_spin.setValue(int(round(float((fx.get("hpf") or {}).get("freq_hz", 35.0)))))
                self.lpf_freq_spin.setValue(int(round(float((fx.get("lpf") or {}).get("freq_hz", 20000.0)))))
            finally:
                self._updating = False
        self._sync_eq_readout()
        self._audio.update_live_dsp(self._cue.id)
        self.cue_modified.emit()

    def _on_eq_width_slider(self, width_hz: int) -> None:
        if self._updating or self._cue is None:
            return
        bands = (self._cue.fx or {}).get("eq_bands") or []
        idx = self.eq_widget.selected_band
        if 0 <= idx < len(bands):
            bands[idx]["bandwidth_hz"] = float(width_hz)
            bands[idx]["enabled"] = True
            self._sync_eq_readout()
            self.eq_widget.update()
            self._audio.update_live_dsp(self._cue.id)

    def _reset_eq_width_default(self, _pos=None) -> None:
        idx = self.eq_widget.selected_band
        d_bands = default_audio_fx()["eq_bands"]
        if 0 <= idx < len(d_bands):
            self.eq_width_slider.setValue(int(d_bands[idx]["bandwidth_hz"]))
            self.cue_modified.emit()

    def _apply_settings(self) -> None:
        if self._updating or self._cue is None:
            return
        is_audio = isinstance(self._cue, MediaCue)
        if is_audio:
            prev_bus = self._cue.output_bus
            self._cue.output_bus = self.bus_combo.currentText() or "Main L/R"
            if self._cue.output_bus != prev_bus:
                self._rebuild_sends_and_routing_ui()
        self._cue.playback_rate = self.rate_spin.value()
        self._cue.preserve_pitch = self.preserve_pitch_chk.isChecked()
        try:
            self._cue.fade_in_ms = max(0, int(round(float(self.fade_in_edit.text().strip() or "0") * 1000.0)))
        except ValueError:
            pass
        try:
            self._cue.fade_out_ms = max(0, int(round(float(self.fade_out_edit.text().strip() or "0") * 1000.0)))
        except ValueError:
            pass
        self._cue.loop_enabled = self.loop_chk.isChecked()
        is_inf = self.loop_inf_chk.isChecked()
        self.loop_inf_chk.setEnabled(self._cue.loop_enabled)
        self.loop_count_spin.setEnabled(self._cue.loop_enabled and not is_inf)
        self._cue.loop_count = -1 if is_inf else self.loop_count_spin.value()
        self._cue.loop_crossfade_enabled = self.loop_xfade_chk.isChecked()
        self._cue.loop_crossfade_ms = self.loop_xfade_spin.value()
        self.loop_xfade_chk.setEnabled(True)
        self.loop_xfade_spin.setEnabled(self._cue.loop_crossfade_enabled)

        if is_audio:
            fx = self._cue.fx
            fx["eq_enabled"] = self.eq_enable_btn.isChecked()
            fx["pitch_semitones"] = self.pitch_slider.value() / 10.0
            self.pitch_lbl.setText(f"{fx['pitch_semitones']:+.1f} st")

            fx["hpf"]["enabled"] = self.hpf_chk.isChecked()
            fx["hpf"]["freq_hz"] = float(self.hpf_freq_spin.value())
            fx["lpf"]["enabled"] = self.lpf_chk.isChecked()
            fx["lpf"]["freq_hz"] = float(self.lpf_freq_spin.value())

            fx["compressor"]["enabled"] = self.comp_chk.isChecked()
            fx["compressor"]["ceiling_db"] = self.comp_ceiling_slider.value() / 10.0
            fx["compressor"]["makeup_db"] = float(self.comp_makeup_slider.value())
            self.comp_ceiling_lbl.setText(f"{fx['compressor']['ceiling_db']:.1f} dB")
            self.comp_makeup_lbl.setText(f"+{self.comp_makeup_slider.value()} dB")
            self.comp_curve.set_comp(fx["compressor"])

            fx["delay"]["enabled"] = self.delay_chk.isChecked()
            fx["delay"]["delay_ms"] = self.delay_ms_slider.value()
            fx["delay"]["feedback"] = self.delay_fb_slider.value() / 100.0
            fx["delay"]["mix"] = self.delay_mix_slider.value() / 100.0
            self.delay_ms_lbl.setText(f"{self.delay_ms_slider.value()} ms")
            self.delay_fb_lbl.setText(f"{self.delay_fb_slider.value()}%")
            self.delay_mix_lbl.setText(f"{self.delay_mix_slider.value()}%")

            fx["reverb"]["enabled"] = self.reverb_chk.isChecked()
            fx["reverb"]["room_size"] = self.rev_room_slider.value() / 100.0
            fx["reverb"]["damping"] = self.rev_damp_slider.value() / 100.0
            fx["reverb"]["wet_dry"] = self.rev_wet_slider.value() / 100.0
            self.rev_room_lbl.setText(f"{self.rev_room_slider.value()}%")
            self.rev_damp_lbl.setText(f"{self.rev_damp_slider.value()}%")
            self.rev_wet_lbl.setText(f"{self.rev_wet_slider.value()}%")

            self.eq_widget.update()
            self._audio.update_live_dsp(self._cue.id)
        self.cue_modified.emit()
