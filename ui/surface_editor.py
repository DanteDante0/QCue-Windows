"""Interactive N x M projection surface mesh editor, Output Display picker, Vignette, and Video/Image/TextCue."""

from __future__ import annotations

import math
from pathlib import Path

from PySide6.QtCore import QPointF, Qt, Signal
from PySide6.QtGui import QBrush, QColor, QDoubleValidator, QGuiApplication, QPainter, QPen
from PySide6.QtWidgets import (
    QCheckBox,
    QColorDialog,
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSlider,
    QSpinBox,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from core.show_model import (
    ImageCue,
    ProjectionSurface,
    Show,
    TextCue,
    VideoCue,
    default_vignette,
    make_relative_media_path,
)
from media.transcoder import classify_media_extension
from media.video_gl import (
    BLEND_MODES,
    VIGNETTE_STYLES,
    StagePreviewWidget,
    VideoStageManager,
    subdivide_grid_axis,
)
from ui.slider_utils import enable_right_click_reset, make_toggle_button


class MediaDropButton(QPushButton):
    """Button that also accepts dragged video/image files to replace cue media."""

    file_dropped = Signal(str)

    def __init__(self, text: str, parent=None) -> None:
        super().__init__(text, parent)
        self.setAcceptDrops(True)
        self.setToolTip("Click to browse or drag & drop a video/image file here to replace.")

    def dragEnterEvent(self, event) -> None:
        if self._extract_path(event.mimeData()):
            event.acceptProposedAction()
            return
        event.ignore()

    def dragMoveEvent(self, event) -> None:
        if self._extract_path(event.mimeData()):
            event.acceptProposedAction()
            return
        event.ignore()

    def dropEvent(self, event) -> None:
        path = self._extract_path(event.mimeData())
        if path:
            self.file_dropped.emit(path)
            event.acceptProposedAction()
            return
        event.ignore()

    def _extract_path(self, mime) -> str | None:
        if not mime.hasUrls():
            return None
        for url in mime.urls():
            if url.isLocalFile():
                p = url.toLocalFile()
                if classify_media_extension(p) in ("video", "image"):
                    return p
        return None


class MeshCanvas(QWidget):
    """Interactive draggable N x M vertex mesh editor."""

    mesh_changed = Signal()
    zoom_changed = Signal(float)
    point_selected = Signal(int, int)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setMinimumSize(140, 85)
        self._surface: ProjectionSurface | None = None
        self._aspect: float = 16.0 / 9.0
        self._drag_rc: tuple[int, int] | None = None
        self._selected_rc: tuple[int, int] | None = (0, 0)
        self._zoom: float = 1.0
        self._pan_x: float = 0.0
        self._pan_y: float = 0.0
        self._panning: bool = False
        self._pan_last_pos: QPointF | None = None
        self.setToolTip(
            "Drag vertices (can drag outside the projector frame). "
            "Scroll/wheel to zoom (0.25x–4.0x); right-drag or middle-drag to pan; double-click to reset view."
        )

    def set_surface(self, surface: ProjectionSurface | None) -> None:
        self._surface = surface
        self.update()

    def set_zoom(self, zoom: float) -> None:
        self._zoom = max(0.25, min(4.0, float(zoom)))
        self.zoom_changed.emit(self._zoom)
        self.update()

    def reset_view(self) -> None:
        self._zoom = 1.0
        self._pan_x = 0.0
        self._pan_y = 0.0
        self.zoom_changed.emit(self._zoom)
        self.update()

    def set_aspect_ratio(self, aspect: float) -> None:
        self._aspect = max(0.25, min(5.0, float(aspect)))
        self.update()

    def _stage_base_rect(self) -> tuple[float, float, float, float]:
        avail = self.rect().adjusted(10, 10, -10, -10)
        aw = max(1.0, float(avail.width()))
        ah = max(1.0, float(avail.height()))
        ar = self._aspect
        if aw / ah > ar:
            h = ah
            w = h * ar
        else:
            w = aw
            h = w / ar
        return avail.center().x(), avail.center().y(), w, h

    def _norm_to_px(self, nx: float, ny: float) -> tuple[float, float]:
        cx, cy, w, h = self._stage_base_rect()
        px = cx + (nx - 0.5 - self._pan_x) * w * self._zoom
        py = cy + (ny - 0.5 - self._pan_y) * h * self._zoom
        return px, py

    def _px_to_norm(self, px: float, py: float) -> tuple[float, float]:
        cx, cy, w, h = self._stage_base_rect()
        nx = 0.5 + self._pan_x + (px - cx) / max(1.0, w * self._zoom)
        ny = 0.5 + self._pan_y + (py - cy) / max(1.0, h * self._zoom)
        return nx, ny

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.fillRect(self.rect(), QColor("#040605"))

        # Projector output perimeter (0..1 normalized stage bounds)
        x0, y0 = self._norm_to_px(0.0, 0.0)
        x1, y1 = self._norm_to_px(1.0, 1.0)
        stage_pen = QPen(QColor("#2E4435"), 1.5, Qt.DashLine if self._zoom < 0.99 else Qt.SolidLine)
        painter.setPen(stage_pen)
        painter.drawRect(int(round(x0)), int(round(y0)), int(round(x1 - x0)), int(round(y1 - y0)))
        if self._surface is None:
            return

        grid = self._surface.control_points
        painter.setPen(QPen(QColor("#1E5631"), 1.5))
        for r in range(len(grid)):
            for c in range(len(grid[r])):
                p = grid[r][c]
                px, py = self._norm_to_px(p["x"], p["y"])
                if c + 1 < len(grid[r]):
                    pn = grid[r][c + 1]
                    nx, ny = self._norm_to_px(pn["x"], pn["y"])
                    painter.drawLine(int(round(px)), int(round(py)), int(round(nx)), int(round(ny)))
                if r + 1 < len(grid):
                    pb = grid[r + 1][c]
                    bx, by = self._norm_to_px(pb["x"], pb["y"])
                    painter.drawLine(int(round(px)), int(round(py)), int(round(bx)), int(round(by)))

        for r in range(len(grid)):
            for c in range(len(grid[r])):
                p = grid[r][c]
                px, py = self._norm_to_px(p["x"], p["y"])
                is_dragged = self._drag_rc == (r, c)
                is_selected = self._selected_rc == (r, c)
                if is_selected or is_dragged:
                    glow_col = QColor(255, 209, 102, 85) if is_dragged else QColor(80, 200, 120, 95)
                    painter.setBrush(QBrush(glow_col))
                    painter.setPen(Qt.NoPen)
                    painter.drawEllipse(QPointF(px, py), 14, 14)
                    painter.setBrush(QBrush(QColor("#FFD166" if is_dragged else "#7FFF9E")))
                    painter.setPen(QPen(QColor("#FFFFFF"), 2.0))
                    painter.drawEllipse(QPointF(px, py), 7.5, 7.5)
                else:
                    painter.setBrush(QBrush(QColor("#50C878")))
                    painter.setPen(QPen(QColor("#000000"), 1.5))
                    painter.drawEllipse(QPointF(px, py), 6, 6)

    def mousePressEvent(self, event) -> None:
        if self._surface is None:
            return
        pos = event.position()
        if event.button() in (Qt.RightButton, Qt.MiddleButton) or (
            event.button() == Qt.LeftButton and (event.modifiers() & Qt.AltModifier)
        ):
            self._panning = True
            self._pan_last_pos = pos
            return
        best_rc: tuple[int, int] | None = None
        best_dist = 14.0
        for r, row in enumerate(self._surface.control_points):
            for c, pt in enumerate(row):
                px, py = self._norm_to_px(pt["x"], pt["y"])
                d = math.hypot(pos.x() - px, pos.y() - py)
                if d <= best_dist:
                    best_dist = d
                    best_rc = (r, c)
        if best_rc is not None:
            self._drag_rc = best_rc
            self._selected_rc = best_rc
            self.point_selected.emit(best_rc[0], best_rc[1])
            self.update()

    def mouseMoveEvent(self, event) -> None:
        pos = event.position()
        if self._panning and self._pan_last_pos is not None:
            base = self.rect().adjusted(10, 10, -10, -10)
            dx = (pos.x() - self._pan_last_pos.x()) / max(1.0, float(base.width()) * self._zoom)
            dy = (pos.y() - self._pan_last_pos.y()) / max(1.0, float(base.height()) * self._zoom)
            self._pan_x = max(-3.0, min(3.0, self._pan_x - dx))
            self._pan_y = max(-3.0, min(3.0, self._pan_y - dy))
            self._pan_last_pos = pos
            self.update()
            return
        if self._surface is None or self._drag_rc is None:
            return
        nx, ny = self._px_to_norm(pos.x(), pos.y())
        nx = max(-3.0, min(4.0, nx))
        ny = max(-3.0, min(4.0, ny))
        r, c = self._drag_rc
        self._surface.control_points[r][c]["x"] = round(nx, 4)
        self._surface.control_points[r][c]["y"] = round(ny, 4)
        self.mesh_changed.emit()
        self.update()

    def mouseReleaseEvent(self, event) -> None:
        self._drag_rc = None
        self._panning = False
        self._pan_last_pos = None
        self.update()

    def mouseDoubleClickEvent(self, event) -> None:
        self.reset_view()

    def wheelEvent(self, event) -> None:
        delta = event.angleDelta().y()
        if delta == 0:
            delta = event.pixelDelta().y()
        if delta == 0:
            return
        factor = 1.12 if delta > 0 else (1.0 / 1.12)
        pos = event.position()
        nx_before, ny_before = self._px_to_norm(pos.x(), pos.y())
        new_zoom = max(0.25, min(4.0, self._zoom * factor))
        if abs(new_zoom - self._zoom) < 1e-6:
            return
        self._zoom = new_zoom
        nx_after, ny_after = self._px_to_norm(pos.x(), pos.y())
        self._pan_x = max(-3.0, min(3.0, self._pan_x + (nx_before - nx_after)))
        self._pan_y = max(-3.0, min(3.0, self._pan_y + (ny_before - ny_after)))
        self.zoom_changed.emit(self._zoom)
        self.update()
        event.accept()


class SurfaceEditorWidget(QWidget):
    """Tab 3: N x M surface mapper, output display picker, Vignette editor, preview, Video/Image/Text."""

    show_modified = Signal()
    reencode_requested = Signal(object)  # VideoCue
    video_file_chosen = Signal(object, str)  # VideoCue, chosen_path
    image_file_chosen = Signal(object, str)  # ImageCue, chosen_path
    output_display_changed = Signal(int)  # display_index
    blackout_display_toggled = Signal(bool)  # True -> fullscreen black on selected display

    def __init__(self, stage_manager: VideoStageManager, parent=None) -> None:
        super().__init__(parent)
        self._manager = stage_manager
        self._show: Show | None = None
        self._project_root: Path | None = None
        self._cue: VideoCue | ImageCue | TextCue | None = None
        self._updating = False
        self._locked_ratio = 1.0

        root = QHBoxLayout(self)
        root.setContentsMargins(6, 6, 6, 6)
        root.setSpacing(8)

        # Left: Sub-tabbed Surface Mapper (Mesh & Output | Vignette)
        left_tabs = QTabWidget()

        mesh_tab = QWidget()
        mesh_layout = QVBoxLayout(mesh_tab)
        mesh_layout.setContentsMargins(4, 4, 4, 4)

        surf_top1 = QHBoxLayout()
        surf_top2 = QHBoxLayout()
        self.surface_combo = QComboBox()
        self.surface_combo.setEditable(True)
        self.surface_combo.setInsertPolicy(QComboBox.NoInsert)
        self.surface_combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.surface_combo.setMinimumContentsLength(10)
        self.surface_combo.setToolTip("Select a surface, or edit the text and press Enter to rename it")
        self.display_combo = QComboBox()
        self.display_combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.display_combo.setMinimumContentsLength(10)
        self.stage_mode_combo = QComboBox()
        self.stage_mode_combo.addItems(["Fullscreen", "Windowed"])
        self.stage_mode_combo.setToolTip("Fullscreen for projectors, Windowed for 1-display testing")
        self.refresh_disp_btn = QPushButton("↻")
        self.refresh_disp_btn.setMaximumWidth(28)
        self.refresh_disp_btn.setToolTip("Refresh connected displays")
        self.blackout_disp_btn = QPushButton("Blackout")
        self.blackout_disp_btn.setCheckable(True)
        self.blackout_disp_btn.setToolTip("Cover selected display in pure black (hides desktop, mouse, taskbar)")
        self.add_row_btn = QPushButton("+ Row")
        self.add_col_btn = QPushButton("+ Col")
        self.reset_mesh_btn = QPushButton("Reset 2x2")
        self.test_grid_chk = make_toggle_button("Test Pattern")
        self.mesh_zoom_out_btn = QPushButton("−")
        self.mesh_zoom_out_btn.setMaximumWidth(26)
        self.mesh_zoom_out_btn.setToolTip("Zoom out mesh canvas (drag points outside perimeter)")
        self.mesh_zoom_reset_btn = QPushButton("100%")
        self.mesh_zoom_reset_btn.setMaximumWidth(48)
        self.mesh_zoom_reset_btn.setToolTip("Reset mesh canvas zoom & pan")
        self.mesh_zoom_in_btn = QPushButton("+")
        self.mesh_zoom_in_btn.setMaximumWidth(26)
        self.mesh_zoom_in_btn.setToolTip("Zoom in mesh canvas for fine vertex control")

        for w in (
            self.surface_combo,
            QLabel("Out:"),
            self.display_combo,
            self.stage_mode_combo,
            self.refresh_disp_btn,
            self.blackout_disp_btn,
        ):
            surf_top1.addWidget(w)
        surf_top1.addStretch(1)
        for w in (
            self.add_row_btn,
            self.add_col_btn,
            self.reset_mesh_btn,
            self.test_grid_chk,
            self.mesh_zoom_out_btn,
            self.mesh_zoom_reset_btn,
            self.mesh_zoom_in_btn,
        ):
            surf_top2.addWidget(w)
        surf_top2.addStretch(1)
        mesh_layout.addLayout(surf_top1)
        mesh_layout.addLayout(surf_top2)

        self.mesh_canvas = MeshCanvas()
        self.mesh_zoom_out_btn.clicked.connect(lambda: self.mesh_canvas.set_zoom(self.mesh_canvas._zoom / 1.25))
        self.mesh_zoom_in_btn.clicked.connect(lambda: self.mesh_canvas.set_zoom(self.mesh_canvas._zoom * 1.25))
        self.mesh_zoom_reset_btn.clicked.connect(self.mesh_canvas.reset_view)
        self.mesh_canvas.zoom_changed.connect(
            lambda z: self.mesh_zoom_reset_btn.setText(f"{int(round(z * 100))}%")
        )
        mesh_layout.addWidget(self.mesh_canvas, 1)

        dot_row = QHBoxLayout()
        dot_row.setContentsMargins(0, 0, 0, 0)
        dot_row.setSpacing(6)
        self.dot_coord_lbl = QLabel("Dot (0,0):")
        self.dot_coord_lbl.setStyleSheet("color: #9be9a8; font-weight: 600; font-size: 11px;")
        self.dot_x_spin = QDoubleSpinBox()
        self.dot_x_spin.setRange(-3.0, 4.0)
        self.dot_x_spin.setSingleStep(0.001)
        self.dot_x_spin.setDecimals(4)
        self.dot_x_spin.setMaximumWidth(92)
        self.dot_x_spin.setPrefix("X: ")
        self.dot_x_spin.setToolTip("Fine X position of the selected mapping vertex")
        self.dot_y_spin = QDoubleSpinBox()
        self.dot_y_spin.setRange(-3.0, 4.0)
        self.dot_y_spin.setSingleStep(0.001)
        self.dot_y_spin.setDecimals(4)
        self.dot_y_spin.setMaximumWidth(92)
        self.dot_y_spin.setPrefix("Y: ")
        self.dot_y_spin.setToolTip("Fine Y position of the selected mapping vertex")
        self.dot_reset_btn = QPushButton("↺")
        self.dot_reset_btn.setFixedWidth(28)
        self.dot_reset_btn.setToolTip("Reset selected dot to its default grid position")
        dot_row.addWidget(self.dot_coord_lbl)
        dot_row.addWidget(self.dot_x_spin)
        dot_row.addWidget(self.dot_y_spin)
        dot_row.addWidget(self.dot_reset_btn)
        dot_row.addStretch(1)
        mesh_layout.addLayout(dot_row)

        left_tabs.addTab(mesh_tab, "Surface Mesh & Output")

        # Vignette sub-tab: one clear labeled row per control inside a compact scroll area
        vig_scroll = QScrollArea()
        vig_scroll.setWidgetResizable(True)
        vig_tab = QWidget()
        vig_layout = QFormLayout(vig_tab)
        vig_layout.setContentsMargins(6, 6, 6, 6)
        vig_layout.setSpacing(4)
        self.vig_enable_chk = make_toggle_button("Enable Vignette")
        self.vig_style_combo = QComboBox()
        self.vig_style_combo.addItems(list(VIGNETTE_STYLES))
        self.vig_style_combo.setCurrentText("linear_sides")
        self.vig_size_sl = self._make_pct_slider(10, 100, 90)
        self.vig_width_sl = self._make_pct_slider(20, 100, 100)
        self.vig_height_sl = self._make_pct_slider(20, 100, 100)
        self.vig_depth_sl = self._make_pct_slider(0, 100, 100)
        self.vig_soft_sl = self._make_pct_slider(1, 100, 20)
        self.vig_left_sl = self._make_pct_slider(0, 50, 15)
        self.vig_right_sl = self._make_pct_slider(0, 50, 15)
        self.vig_top_sl = self._make_pct_slider(0, 50, 15)
        self.vig_bot_sl = self._make_pct_slider(0, 50, 15)

        self._vig_labels: dict[QSlider, QLabel] = {}
        vig_layout.addRow(self.vig_enable_chk, self.vig_style_combo)
        for label_text, slider in (
            ("Size:", self.vig_size_sl),
            ("Width:", self.vig_width_sl),
            ("Height:", self.vig_height_sl),
            ("Depth:", self.vig_depth_sl),
            ("Softness:", self.vig_soft_sl),
            ("Left Edge:", self.vig_left_sl),
            ("Right Edge:", self.vig_right_sl),
            ("Top Edge:", self.vig_top_sl),
            ("Bottom Edge:", self.vig_bot_sl),
        ):
            row_w, val_lbl = self._slider_with_label(slider, "%")
            self._vig_labels[slider] = val_lbl
            vig_layout.addRow(label_text, row_w)
        vig_scroll.setWidget(vig_tab)
        left_tabs.addTab(vig_scroll, "Vignette")

        # Global Transform & Crop sub-tab (applies to ALL Video & Image cues as first chain step)
        g_xform_scroll = QScrollArea()
        g_xform_scroll.setWidgetResizable(True)
        g_xform_panel = QWidget()
        g_xform_layout = QFormLayout(g_xform_panel)
        g_xform_layout.setContentsMargins(6, 6, 6, 6)
        g_xform_layout.setSpacing(4)

        g_banner = QLabel(
            "⚠ GLOBAL TRANSFORM & CROP — Applies to ALL Video & Image Cues\n"
            "(Runs FIRST in chain; each cue's Transform & Crop stacks on top)"
        )
        g_banner.setWordWrap(True)
        g_banner.setStyleSheet(
            "background-color: #2A1F05; color: #FFD166; border: 1px solid #E5A00D; "
            "border-radius: 4px; padding: 6px; font-weight: 700;"
        )
        g_xform_layout.addRow(g_banner)

        self.g_lock_ratio_chk = make_toggle_button("Lock Aspect Ratio")
        self.g_lock_ratio_chk.setChecked(True)
        self.g_reset_xform_btn = QPushButton("Reset Global Transform & Crop")

        self.g_trans_x_sl = self._make_pct_slider(-100, 100, 0)
        g_tx_row, self.g_trans_x_lbl = self._slider_with_label(self.g_trans_x_sl, "%")
        self.g_trans_y_sl = self._make_pct_slider(-100, 100, 0)
        g_ty_row, self.g_trans_y_lbl = self._slider_with_label(self.g_trans_y_sl, "%")

        self.g_scale_x_sl = self._make_pct_slider(10, 300, 100)
        g_sx_row, self.g_scale_x_lbl = self._slider_with_label(self.g_scale_x_sl, "%")
        self.g_scale_y_sl = self._make_pct_slider(10, 300, 100)
        g_sy_row, self.g_scale_y_lbl = self._slider_with_label(self.g_scale_y_sl, "%")

        self.g_rotate_sl = self._make_pct_slider(-180, 180, 0)
        g_rot_row, self.g_rotate_lbl = self._slider_with_label(self.g_rotate_sl, "°")

        self.g_flip_h_chk = make_toggle_button("Flip H")
        self.g_flip_v_chk = make_toggle_button("Flip V")

        self.g_crop_top_sl = self._make_pct_slider(0, 48, 0)
        g_ct_row, self.g_crop_top_lbl = self._slider_with_label(self.g_crop_top_sl, "%")
        self.g_crop_bot_sl = self._make_pct_slider(0, 48, 0)
        g_cb_row, self.g_crop_bot_lbl = self._slider_with_label(self.g_crop_bot_sl, "%")
        self.g_crop_left_sl = self._make_pct_slider(0, 48, 0)
        g_cl_row, self.g_crop_left_lbl = self._slider_with_label(self.g_crop_left_sl, "%")
        self.g_crop_right_sl = self._make_pct_slider(0, 48, 0)
        g_cr_row, self.g_crop_right_lbl = self._slider_with_label(self.g_crop_right_sl, "%")

        g_xform_layout.addRow(self.g_lock_ratio_chk, self.g_reset_xform_btn)
        g_xform_layout.addRow("Global Move X:", g_tx_row)
        g_xform_layout.addRow("Global Move Y:", g_ty_row)
        g_xform_layout.addRow("Global Scale W:", g_sx_row)
        g_xform_layout.addRow("Global Scale H:", g_sy_row)
        g_xform_layout.addRow("Global Rotate:", g_rot_row)
        g_xform_layout.addRow("Global Flip:", self._hbox(self.g_flip_h_chk, self.g_flip_v_chk))
        g_xform_layout.addRow("Global Crop Top:", g_ct_row)
        g_xform_layout.addRow("Global Crop Bottom:", g_cb_row)
        g_xform_layout.addRow("Global Crop Left:", g_cl_row)
        g_xform_layout.addRow("Global Crop Right:", g_cr_row)
        g_xform_scroll.setWidget(g_xform_panel)
        left_tabs.addTab(g_xform_scroll, "🌐 Global Transform")

        # Global Color Filters sub-tab (applies to ALL Video & Image cues unless bypassed)
        g_fx_scroll = QScrollArea()
        g_fx_scroll.setWidgetResizable(True)
        g_fx_panel = QWidget()
        g_fx_layout = QFormLayout(g_fx_panel)
        g_fx_layout.setContentsMargins(6, 6, 6, 6)
        g_fx_layout.setSpacing(4)

        g_fx_banner = QLabel(
            "⚠ GLOBAL COLOR FILTERS — Applies to ALL Video & Image Cues\n"
            "(Runs FIRST in chain; check 'Bypass Global' on a cue to skip)"
        )
        g_fx_banner.setWordWrap(True)
        g_fx_banner.setStyleSheet(
            "background-color: #2A1F05; color: #FFD166; border: 1px solid #E5A00D; "
            "border-radius: 4px; padding: 6px; font-weight: 700;"
        )
        g_fx_layout.addRow(g_fx_banner)

        self.g_fx_bw_chk = make_toggle_button("Black & White")
        self.g_fx_sepia_chk = make_toggle_button("Sepia")
        self.g_fx_invert_chk = make_toggle_button("Invert")
        self.g_fx_colorize_chk = make_toggle_button("Colorize")
        self._g_fx_colorize_hex = "#FF9900"
        self.g_fx_colorize_btn = QPushButton("Global Tint")
        self.g_fx_colorize_btn.setStyleSheet(f"background-color: {self._g_fx_colorize_hex}; color: #000000;")
        self.g_fx_reset_btn = QPushButton("Reset Global Filters")

        self.g_fx_bw_blend_sl = self._make_pct_slider(0, 100, 100)
        g_fx_bw_row, self.g_fx_bw_blend_lbl = self._slider_with_label(self.g_fx_bw_blend_sl, "%")
        self.g_fx_sepia_blend_sl = self._make_pct_slider(0, 100, 100)
        g_fx_sepia_row, self.g_fx_sepia_blend_lbl = self._slider_with_label(self.g_fx_sepia_blend_sl, "%")
        self.g_fx_invert_blend_sl = self._make_pct_slider(0, 100, 100)
        g_fx_invert_row, self.g_fx_invert_blend_lbl = self._slider_with_label(self.g_fx_invert_blend_sl, "%")
        self.g_fx_colorize_blend_sl = self._make_pct_slider(0, 100, 100)
        g_fx_colorize_row, self.g_fx_colorize_blend_lbl = self._slider_with_label(self.g_fx_colorize_blend_sl, "%")

        self.g_fx_bright_sl = self._make_pct_slider(-100, 100, 0)
        g_fx_b_row, self.g_fx_bright_lbl = self._slider_with_label(self.g_fx_bright_sl, "%")
        self.g_fx_contrast_sl = self._make_pct_slider(0, 300, 100)
        g_fx_c_row, self.g_fx_contrast_lbl = self._slider_with_label(self.g_fx_contrast_sl, "%")
        self.g_fx_gamma_sl = self._make_pct_slider(20, 300, 100)
        g_fx_g_row, self.g_fx_gamma_lbl = self._slider_with_label(self.g_fx_gamma_sl, "")
        self.g_fx_gamma_lbl.setText("1.00")
        self.g_fx_gain_sl = self._make_pct_slider(0, 300, 100)
        g_fx_gn_row, self.g_fx_gain_lbl = self._slider_with_label(self.g_fx_gain_sl, "%")

        g_fx_layout.addRow(self.g_fx_bw_chk, g_fx_bw_row)
        g_fx_layout.addRow(self.g_fx_sepia_chk, g_fx_sepia_row)
        g_fx_layout.addRow(self.g_fx_invert_chk, g_fx_invert_row)
        g_fx_layout.addRow(self.g_fx_colorize_chk, g_fx_colorize_row)
        g_fx_layout.addRow("Tint / Reset:", self._hbox(self.g_fx_colorize_btn, self.g_fx_reset_btn))
        g_fx_layout.addRow("Global Brightness:", g_fx_b_row)
        g_fx_layout.addRow("Global Contrast:", g_fx_c_row)
        g_fx_layout.addRow("Global Gamma:", g_fx_g_row)
        g_fx_layout.addRow("Global Gain / Exp:", g_fx_gn_row)
        g_fx_scroll.setWidget(g_fx_panel)
        left_tabs.addTab(g_fx_scroll, "🌐 Global Filters")

        root.addWidget(left_tabs, 2)

        # Middle: Live Stage Preview Thumbnail + Preview Scrub Slider
        prev_box = QGroupBox("Stage Output Preview")
        prev_layout = QVBoxLayout(prev_box)
        self.preview_widget = StagePreviewWidget(stage_manager)
        self.preview_widget.setMinimumSize(180, 110)
        prev_layout.addWidget(self.preview_widget, 1)
        scrub_row = QHBoxLayout()
        self.preview_scrub_sl = QSlider(Qt.Horizontal)
        self.preview_scrub_sl.setRange(0, 1000)
        self.preview_scrub_sl.setValue(0)
        self.preview_scrub_sl.setToolTip("Scrub through video content to preview transforms/crop/vignette")
        self.preview_scrub_lbl = QLabel("0.0s")
        self.preview_scrub_lbl.setMinimumWidth(42)
        scrub_row.addWidget(QLabel("Scrub:"))
        scrub_row.addWidget(self.preview_scrub_sl, 1)
        scrub_row.addWidget(self.preview_scrub_lbl)
        prev_layout.addLayout(scrub_row)
        root.addWidget(prev_box, 3)

        # Right: Tabbed Video / Image / Text Cue Properties (Cue & Opacity | Transform & Crop)
        cue_tabs = QTabWidget()

        # Sub-tab A: Cue & Opacity / Crossfade / Text
        cue_scroll = QScrollArea()
        cue_scroll.setWidgetResizable(True)
        cue_panel = QWidget()
        cue_layout = QFormLayout(cue_panel)
        cue_layout.setContentsMargins(6, 6, 6, 6)
        cue_layout.setSpacing(5)
        self.browse_video_btn = MediaDropButton("Select / Drop Video or Image...")
        self.reencode_btn = QPushButton("Re-encode Video (H.264 / Res)...")

        self.opacity_slider = self._make_pct_slider(0, 100, 100)
        opacity_row, self.opacity_lbl = self._slider_with_label(self.opacity_slider, "%")

        xf_val = QDoubleValidator(0.0, 60.0, 2, self)
        self.fade_in_edit = QLineEdit("0.0")
        self.fade_in_edit.setValidator(xf_val)
        self.fade_in_edit.setPlaceholderText("0.0s")
        self.fade_in_edit.setToolTip("Crossfade In duration in seconds (0.0 – 60.0)")
        self.fade_out_edit = QLineEdit("0.0")
        self.fade_out_edit.setValidator(xf_val)
        self.fade_out_edit.setPlaceholderText("0.0s")
        self.fade_out_edit.setToolTip("Auto Crossfade Out duration in seconds before end (0.0 – 60.0)")

        self.blend_combo = QComboBox()
        self.blend_combo.addItems(list(BLEND_MODES))
        self.z_order_spin = QSpinBox()
        self.z_order_spin.setRange(-100, 100)
        self.z_order_spin.setValue(0)
        self.z_order_spin.setToolTip("Layer stacking order (higher numbers draw on top of lower layers)")
        self.display_mode_combo = QComboBox()
        self.display_mode_combo.addItem("Follow Toolbar", "auto")
        self.display_mode_combo.addItem("Windowed (Main Display)", "windowed")
        self.display_mode_combo.addItem("Fullscreen", "fullscreen")
        self.text_edit = QPlainTextEdit()
        self.text_edit.setMaximumHeight(58)
        self.font_size_spin = QSpinBox()
        self.font_size_spin.setRange(12, 240)
        self.font_size_spin.setValue(64)
        self.text_color_edit = QLineEdit("#FFFFFFFF")
        self.align_combo = QComboBox()
        self.align_combo.addItems(["center", "left", "right"])

        cue_layout.setRowWrapPolicy(QFormLayout.DontWrapRows)
        cue_layout.setFieldGrowthPolicy(QFormLayout.ExpandingFieldsGrow)
        cue_layout.setLabelAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.browse_video_btn.setText("Select / Drop Video…")
        self.reencode_btn.setText("Re-encode (H.264)…")
        self.fade_in_edit.setFixedWidth(64)
        self.fade_out_edit.setFixedWidth(64)
        self.font_size_spin.setFixedWidth(64)
        self.text_color_edit.setFixedWidth(88)
        btn_row = QHBoxLayout()
        btn_row.setContentsMargins(0, 0, 0, 0)
        btn_row.setSpacing(6)
        btn_row.addWidget(self.browse_video_btn, 1)
        btn_row.addWidget(self.reencode_btn, 1)
        cue_layout.addRow(btn_row)

        op_l = QHBoxLayout()
        op_l.setContentsMargins(0, 0, 0, 0)
        op_l.setSpacing(6)
        op_l.addWidget(self.opacity_slider, 1)
        op_l.addWidget(self.opacity_lbl)
        cue_layout.addRow("Opacity:", op_l)

        fade_row = QHBoxLayout()
        fade_row.setContentsMargins(0, 0, 0, 0)
        fade_row.setSpacing(6)
        fade_row.addWidget(self.fade_in_edit)
        fade_row.addWidget(QLabel("Out:"))
        fade_row.addWidget(self.fade_out_edit)
        fade_row.addStretch(1)
        cue_layout.addRow("Fade In (s):", fade_row)
        cue_layout.addRow("Blend Mode:", self.blend_combo)
        cue_layout.addRow("Layer Order:", self.z_order_spin)
        cue_layout.addRow("Output Mode:", self.display_mode_combo)
        cue_layout.addRow("Text:", self.text_edit)

        font_row = QHBoxLayout()
        font_row.setContentsMargins(0, 0, 0, 0)
        font_row.setSpacing(6)
        font_row.addWidget(self.font_size_spin)
        font_row.addWidget(self.text_color_edit)
        font_row.addWidget(self.align_combo)
        font_row.addStretch(1)
        cue_layout.addRow("Font / Color:", font_row)
        cue_scroll.setWidget(cue_panel)
        cue_tabs.addTab(cue_scroll, "Cue")

        # Sub-tab B: Transform (Translate X/Y, Scale W/H + Lock Ratio, Rotate, Flip) & 4-Way Crop
        xform_scroll = QScrollArea()
        xform_scroll.setWidgetResizable(True)
        xform_panel = QWidget()
        xform_layout = QFormLayout(xform_panel)
        xform_layout.setContentsMargins(6, 6, 6, 6)
        xform_layout.setSpacing(4)

        self.lock_ratio_chk = make_toggle_button("Lock Aspect Ratio")
        self.lock_ratio_chk.setChecked(True)
        self.bypass_global_chk = make_toggle_button(
            "Bypass Global (Transform & Filters)",
            "Skip Global Transform & Global Filters for this cue",
        )
        self.reset_xform_btn = QPushButton("Reset Transform & Crop")

        self.trans_x_sl = self._make_pct_slider(-100, 100, 0)
        trans_x_row, self.trans_x_lbl = self._slider_with_label(self.trans_x_sl, "%")
        self.trans_y_sl = self._make_pct_slider(-100, 100, 0)
        trans_y_row, self.trans_y_lbl = self._slider_with_label(self.trans_y_sl, "%")

        self.scale_x_sl = self._make_pct_slider(10, 300, 100)
        scale_x_row, self.scale_x_lbl = self._slider_with_label(self.scale_x_sl, "%")
        self.scale_y_sl = self._make_pct_slider(10, 300, 100)
        scale_y_row, self.scale_y_lbl = self._slider_with_label(self.scale_y_sl, "%")

        self.rotate_sl = self._make_pct_slider(-180, 180, 0)
        rotate_row, self.rotate_lbl = self._slider_with_label(self.rotate_sl, "°")

        self.flip_h_chk = make_toggle_button("Flip H")
        self.flip_v_chk = make_toggle_button("Flip V")

        self.crop_top_sl = self._make_pct_slider(0, 48, 0)
        crop_t_row, self.crop_top_lbl = self._slider_with_label(self.crop_top_sl, "%")
        self.crop_bot_sl = self._make_pct_slider(0, 48, 0)
        crop_b_row, self.crop_bot_lbl = self._slider_with_label(self.crop_bot_sl, "%")
        self.crop_left_sl = self._make_pct_slider(0, 48, 0)
        crop_l_row, self.crop_left_lbl = self._slider_with_label(self.crop_left_sl, "%")
        self.crop_right_sl = self._make_pct_slider(0, 48, 0)
        crop_r_row, self.crop_right_lbl = self._slider_with_label(self.crop_right_sl, "%")

        xform_layout.addRow(self.bypass_global_chk)
        xform_layout.addRow(self.lock_ratio_chk, self.reset_xform_btn)
        xform_layout.addRow("Move X:", trans_x_row)
        xform_layout.addRow("Move Y:", trans_y_row)
        xform_layout.addRow("Scale W:", scale_x_row)
        xform_layout.addRow("Scale H:", scale_y_row)
        xform_layout.addRow("Rotate:", rotate_row)
        xform_layout.addRow("Flip:", self._hbox(self.flip_h_chk, self.flip_v_chk))
        xform_layout.addRow("Crop Top:", crop_t_row)
        xform_layout.addRow("Crop Bottom:", crop_b_row)
        xform_layout.addRow("Crop Left:", crop_l_row)
        xform_layout.addRow("Crop Right:", crop_r_row)
        xform_scroll.setWidget(xform_panel)
        cue_tabs.addTab(xform_scroll, "Transform")

        # Sub-tab C: Color & Tone Filters (B&W, Sepia, Colorize, Invert, Brightness, Contrast, Gamma, Gain)
        fx_scroll = QScrollArea()
        fx_scroll.setWidgetResizable(True)
        fx_panel = QWidget()
        fx_layout = QFormLayout(fx_panel)
        fx_layout.setContentsMargins(6, 6, 6, 6)
        fx_layout.setSpacing(4)

        self.fx_bw_chk = make_toggle_button("Black & White")
        self.fx_sepia_chk = make_toggle_button("Sepia")
        self.fx_invert_chk = make_toggle_button("Invert")
        self.fx_colorize_chk = make_toggle_button("Colorize")
        self._fx_colorize_hex = "#FF9900"
        self.fx_colorize_btn = QPushButton("Tint Color")
        self.fx_colorize_btn.setStyleSheet(f"background-color: {self._fx_colorize_hex}; color: #000000;")
        self.fx_reset_btn = QPushButton("Reset Filters")

        self.fx_bw_blend_sl = self._make_pct_slider(0, 100, 100)
        fx_bw_row, self.fx_bw_blend_lbl = self._slider_with_label(self.fx_bw_blend_sl, "%")
        self.fx_sepia_blend_sl = self._make_pct_slider(0, 100, 100)
        fx_sepia_row, self.fx_sepia_blend_lbl = self._slider_with_label(self.fx_sepia_blend_sl, "%")
        self.fx_invert_blend_sl = self._make_pct_slider(0, 100, 100)
        fx_invert_row, self.fx_invert_blend_lbl = self._slider_with_label(self.fx_invert_blend_sl, "%")
        self.fx_colorize_blend_sl = self._make_pct_slider(0, 100, 100)
        fx_colorize_row, self.fx_colorize_blend_lbl = self._slider_with_label(self.fx_colorize_blend_sl, "%")

        self.fx_bright_sl = self._make_pct_slider(-100, 100, 0)
        fx_b_row, self.fx_bright_lbl = self._slider_with_label(self.fx_bright_sl, "%")
        self.fx_contrast_sl = self._make_pct_slider(0, 300, 100)
        fx_c_row, self.fx_contrast_lbl = self._slider_with_label(self.fx_contrast_sl, "%")
        self.fx_gamma_sl = self._make_pct_slider(20, 300, 100)
        fx_g_row, self.fx_gamma_lbl = self._slider_with_label(self.fx_gamma_sl, "")
        self.fx_gamma_lbl.setText("1.00")
        self.fx_gain_sl = self._make_pct_slider(0, 300, 100)
        fx_gn_row, self.fx_gain_lbl = self._slider_with_label(self.fx_gain_sl, "%")

        fx_layout.addRow(self.fx_bw_chk, fx_bw_row)
        fx_layout.addRow(self.fx_sepia_chk, fx_sepia_row)
        fx_layout.addRow(self.fx_invert_chk, fx_invert_row)
        fx_layout.addRow(self.fx_colorize_chk, fx_colorize_row)
        fx_layout.addRow("Tint / Reset:", self._hbox(self.fx_colorize_btn, self.fx_reset_btn))
        fx_layout.addRow("Brightness:", fx_b_row)
        fx_layout.addRow("Contrast:", fx_c_row)
        fx_layout.addRow("Gamma:", fx_g_row)
        fx_layout.addRow("Gain / Exp:", fx_gn_row)
        fx_scroll.setWidget(fx_panel)
        cue_tabs.addTab(fx_scroll, "Filters")

        root.addWidget(cue_tabs, 4)

        # Signals
        self.surface_combo.currentIndexChanged.connect(self._on_surface_selected)
        if self.surface_combo.lineEdit() is not None:
            self.surface_combo.lineEdit().editingFinished.connect(self._rename_surface_inline)
        self.display_combo.currentIndexChanged.connect(self._on_display_combo_changed)
        self.refresh_disp_btn.clicked.connect(self.refresh_displays)
        self.blackout_disp_btn.toggled.connect(self.blackout_display_toggled.emit)
        self.add_row_btn.clicked.connect(lambda: self._subdivide(1, 0))
        self.add_col_btn.clicked.connect(lambda: self._subdivide(0, 1))
        self.reset_mesh_btn.clicked.connect(self._reset_2x2)
        self.test_grid_chk.toggled.connect(self._manager.set_test_pattern)
        self.preview_scrub_sl.valueChanged.connect(self._on_preview_scrub_changed)
        self.mesh_canvas.mesh_changed.connect(self._on_mesh_changed)
        self.mesh_canvas.point_selected.connect(self._sync_dot_spins)
        self.dot_x_spin.valueChanged.connect(self._on_dot_spin_changed)
        self.dot_y_spin.valueChanged.connect(self._on_dot_spin_changed)
        self.dot_reset_btn.clicked.connect(self._reset_selected_dot)

        self.vig_enable_chk.toggled.connect(self._on_vignette_changed)
        self.vig_style_combo.currentTextChanged.connect(self._on_vignette_changed)
        for sl in self._vig_labels:
            sl.valueChanged.connect(self._on_vignette_changed)

        self.browse_video_btn.clicked.connect(self._browse_video)
        self.browse_video_btn.file_dropped.connect(self._on_media_dropped_on_button)
        self.reencode_btn.clicked.connect(self._request_reencode)
        self.opacity_slider.valueChanged.connect(self._on_cue_props_changed)
        self.fade_in_edit.editingFinished.connect(self._on_cue_props_changed)
        self.fade_out_edit.editingFinished.connect(self._on_cue_props_changed)
        self.blend_combo.currentTextChanged.connect(self._on_cue_props_changed)
        self.z_order_spin.valueChanged.connect(self._on_cue_props_changed)
        self.display_mode_combo.currentIndexChanged.connect(self._on_cue_props_changed)
        self.text_edit.textChanged.connect(self._on_cue_props_changed)
        self.font_size_spin.valueChanged.connect(self._on_cue_props_changed)
        self.text_color_edit.editingFinished.connect(self._on_cue_props_changed)
        self.align_combo.currentTextChanged.connect(self._on_cue_props_changed)

        self.lock_ratio_chk.toggled.connect(self._on_lock_ratio_toggled)
        self.reset_xform_btn.clicked.connect(self._reset_transforms)
        self.g_lock_ratio_chk.toggled.connect(self._on_g_lock_ratio_toggled)
        self.g_scale_x_sl.valueChanged.connect(self._on_g_scale_x_changed)
        self.g_scale_y_sl.valueChanged.connect(self._on_g_scale_y_changed)
        for g_sl in (
            self.g_trans_x_sl,
            self.g_trans_y_sl,
            self.g_rotate_sl,
            self.g_crop_top_sl,
            self.g_crop_bot_sl,
            self.g_crop_left_sl,
            self.g_crop_right_sl,
        ):
            g_sl.valueChanged.connect(self._apply_global_transform)
        self.g_flip_h_chk.toggled.connect(self._apply_global_transform)
        self.g_flip_v_chk.toggled.connect(self._apply_global_transform)
        self.g_reset_xform_btn.clicked.connect(self._reset_global_transform)
        for gfx_chk in (self.g_fx_bw_chk, self.g_fx_sepia_chk, self.g_fx_invert_chk, self.g_fx_colorize_chk):
            gfx_chk.toggled.connect(self._apply_global_filters)
        for gfx_sl in (self.g_fx_bright_sl, self.g_fx_contrast_sl, self.g_fx_gamma_sl, self.g_fx_gain_sl):
            gfx_sl.valueChanged.connect(self._apply_global_filters)
        for gfx_bsl, gfx_bchk in (
            (self.g_fx_bw_blend_sl, self.g_fx_bw_chk),
            (self.g_fx_sepia_blend_sl, self.g_fx_sepia_chk),
            (self.g_fx_invert_blend_sl, self.g_fx_invert_chk),
            (self.g_fx_colorize_blend_sl, self.g_fx_colorize_chk),
        ):
            def _on_g_blend(val: int, ck=gfx_bchk) -> None:
                if not self._updating and val > 0 and not ck.isChecked():
                    ck.blockSignals(True)
                    ck.setChecked(True)
                    ck.blockSignals(False)
                self._apply_global_filters()
            gfx_bsl.valueChanged.connect(_on_g_blend)
        self.g_fx_colorize_btn.clicked.connect(self._pick_global_colorize_tint)
        self.g_fx_reset_btn.clicked.connect(self._reset_global_filters)
        self.bypass_global_chk.toggled.connect(self._on_cue_props_changed)
        self.scale_x_sl.valueChanged.connect(self._on_scale_x_changed)
        self.scale_y_sl.valueChanged.connect(self._on_scale_y_changed)
        for sl in (
            self.trans_x_sl,
            self.trans_y_sl,
            self.rotate_sl,
            self.crop_top_sl,
            self.crop_bot_sl,
            self.crop_left_sl,
            self.crop_right_sl,
        ):
            sl.valueChanged.connect(self._on_cue_props_changed)
        self.flip_h_chk.toggled.connect(self._on_cue_props_changed)
        self.flip_v_chk.toggled.connect(self._on_cue_props_changed)

        for fx_chk in (self.fx_bw_chk, self.fx_sepia_chk, self.fx_invert_chk, self.fx_colorize_chk):
            fx_chk.toggled.connect(self._on_cue_props_changed)
        for fx_sl in (self.fx_bright_sl, self.fx_contrast_sl, self.fx_gamma_sl, self.fx_gain_sl):
            fx_sl.valueChanged.connect(self._on_cue_props_changed)
        for fx_bsl, fx_bchk in (
            (self.fx_bw_blend_sl, self.fx_bw_chk),
            (self.fx_sepia_blend_sl, self.fx_sepia_chk),
            (self.fx_invert_blend_sl, self.fx_invert_chk),
            (self.fx_colorize_blend_sl, self.fx_colorize_chk),
        ):
            def _on_fx_blend(val: int, ck=fx_bchk) -> None:
                if not self._updating and val > 0 and not ck.isChecked():
                    ck.blockSignals(True)
                    ck.setChecked(True)
                    ck.blockSignals(False)
                self._on_cue_props_changed()
            fx_bsl.valueChanged.connect(_on_fx_blend)
        self.fx_colorize_btn.clicked.connect(self._pick_colorize_tint)
        self.fx_reset_btn.clicked.connect(self._reset_color_filters)

        self.refresh_displays()

    def _slider_with_label(self, slider: QSlider, suffix: str = "%") -> tuple[QWidget, QLabel]:
        lbl = QLabel(f"{slider.value()}{suffix}")
        lbl.setMinimumWidth(40)
        lbl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        w = QWidget()
        l = QHBoxLayout(w)
        l.setContentsMargins(0, 0, 0, 0)
        l.addWidget(slider, 1)
        l.addWidget(lbl)
        return w, lbl

    def _make_pct_slider(self, lo: int, hi: int, val: int) -> QSlider:
        s = QSlider(Qt.Horizontal)
        s.setRange(lo, hi)
        s.setValue(val)
        return enable_right_click_reset(s, val)

    def _hbox(self, *widgets) -> QWidget:
        w = QWidget()
        l = QHBoxLayout(w)
        l.setContentsMargins(0, 0, 0, 0)
        for item in widgets:
            l.addWidget(item, 1)
        return w

    def refresh_displays(self) -> None:
        prev = self.display_combo.currentData()
        self.display_combo.blockSignals(True)
        self.display_combo.clear()
        screens = QGuiApplication.screens()
        if not screens:
            self.display_combo.addItem("Display 0 (Default)", 0)
        else:
            for idx, scr in enumerate(screens):
                g = scr.geometry()
                self.display_combo.addItem(f"Disp {idx}: {scr.name()} ({g.width()}x{g.height()})", idx)
        if prev is not None:
            i = self.display_combo.findData(prev)
            if i >= 0:
                self.display_combo.setCurrentIndex(i)
        self.display_combo.blockSignals(False)

    def current_display_index(self) -> int:
        val = self.display_combo.currentData()
        return int(val) if val is not None else 0

    def bind_show(self, show: Show, project_root: Path | None = None) -> None:
        self._show = show
        self._project_root = project_root
        self.preview_widget.set_show(show)
        self.refresh_displays()
        self.surface_combo.clear()
        for s in show.surfaces:
            self.surface_combo.addItem(f"{s.name} ({s.grid_rows}x{s.grid_cols})", s.id)
        self._sync_global_transform_ui()
        self._sync_global_filters_ui()
        self._on_surface_selected()

    def bind_cue(self, cue: VideoCue | ImageCue | TextCue | None) -> None:
        self._cue = cue
        self._updating = True
        try:
            is_video = isinstance(cue, VideoCue)
            is_image = isinstance(cue, ImageCue)
            is_text = isinstance(cue, TextCue)
            self.browse_video_btn.setEnabled(is_video or is_image)
            self.browse_video_btn.setText(
                "Select / Drop Image..." if is_image else "Select / Drop Video (Replace)..."
            )
            self.reencode_btn.setEnabled(is_video and bool(cue and cue.file_path))
            self.text_edit.setEnabled(is_text)
            self.font_size_spin.setEnabled(is_text)
            self.text_color_edit.setEnabled(is_text)
            self.align_combo.setEnabled(is_text)
            if cue is None:
                self.preview_widget.set_preview_cue(None)
                return
            self.preview_scrub_sl.setEnabled(is_video)
            self.preview_scrub_sl.setValue(0)
            self.preview_scrub_lbl.setText("0.0s")
            s_idx = self.surface_combo.findData(cue.surface_id)
            if s_idx >= 0:
                self.surface_combo.setCurrentIndex(s_idx)

            op_pct = int(round(max(0.0, min(1.0, float(cue.opacity))) * 100))
            self.opacity_slider.setValue(op_pct)
            self.opacity_lbl.setText(f"{op_pct}%")

            fade_in_s = max(0.0, min(60.0, float(getattr(cue, "fade_in_ms", 0)) / 1000.0))
            fade_out_s = max(0.0, min(60.0, float(getattr(cue, "fade_out_ms", 0)) / 1000.0))
            self.fade_in_edit.setText(f"{fade_in_s:.2f}".rstrip("0").rstrip(".") or "0.0")
            self.fade_out_edit.setText(f"{fade_out_s:.2f}".rstrip("0").rstrip(".") or "0.0")

            self.blend_combo.setCurrentText(cue.blend_mode)
            self.z_order_spin.setValue(int(getattr(cue, "z_order", 0)))
            dm_idx = self.display_mode_combo.findData(getattr(cue, "display_mode", "auto"))
            self.display_mode_combo.setCurrentIndex(max(0, dm_idx))

            sx = int(round(float(getattr(cue, "scale_x", 1.0)) * 100))
            sy = int(round(float(getattr(cue, "scale_y", 1.0)) * 100))
            self._locked_ratio = sy / max(10, sx)
            self.lock_ratio_chk.setChecked(bool(getattr(cue, "lock_aspect_ratio", True)))
            self.bypass_global_chk.setChecked(bool(getattr(cue, "bypass_global", False)))
            self.bypass_global_chk.setEnabled(isinstance(cue, (VideoCue, ImageCue)))
            self.scale_x_sl.setValue(max(10, min(300, sx)))
            self.scale_y_sl.setValue(max(10, min(300, sy)))
            self.scale_x_lbl.setText(f"{self.scale_x_sl.value()}%")
            self.scale_y_lbl.setText(f"{self.scale_y_sl.value()}%")

            tx = int(round(float(getattr(cue, "translate_x", 0.0)) * 100))
            ty = int(round(float(getattr(cue, "translate_y", 0.0)) * 100))
            self.trans_x_sl.setValue(max(-100, min(100, tx)))
            self.trans_y_sl.setValue(max(-100, min(100, ty)))
            self.trans_x_lbl.setText(f"{self.trans_x_sl.value()}%")
            self.trans_y_lbl.setText(f"{self.trans_y_sl.value()}%")

            rot = int(round(float(getattr(cue, "rotation_deg", 0.0))))
            self.rotate_sl.setValue(max(-180, min(180, rot)))
            self.rotate_lbl.setText(f"{self.rotate_sl.value()}°")
            self.flip_h_chk.setChecked(bool(getattr(cue, "flip_h", False)))
            self.flip_v_chk.setChecked(bool(getattr(cue, "flip_v", False)))

            self.crop_top_sl.setValue(int(round(float(getattr(cue, "crop_top", 0.0)) * 100)))
            self.crop_bot_sl.setValue(int(round(float(getattr(cue, "crop_bottom", 0.0)) * 100)))
            self.crop_left_sl.setValue(int(round(float(getattr(cue, "crop_left", 0.0)) * 100)))
            self.crop_right_sl.setValue(int(round(float(getattr(cue, "crop_right", 0.0)) * 100)))
            self._sync_transform_labels()

            cfx = getattr(cue, "color_fx", None) or {}
            self.fx_bw_chk.setChecked(bool(cfx.get("bw", False)))
            self.fx_sepia_chk.setChecked(bool(cfx.get("sepia", False)))
            self.fx_invert_chk.setChecked(bool(cfx.get("invert", False)))
            self.fx_colorize_chk.setChecked(bool(cfx.get("colorize", False)))
            self._fx_colorize_hex = str(cfx.get("colorize_color") or "#FF9900")
            self.fx_colorize_btn.setStyleSheet(f"background-color: {self._fx_colorize_hex}; color: #000000;")
            self.fx_bright_sl.setValue(max(-100, min(100, int(round(float(cfx.get("brightness", 0.0)) * 100)))))
            self.fx_contrast_sl.setValue(max(0, min(300, int(round(float(cfx.get("contrast", 1.0)) * 100)))))
            self.fx_gamma_sl.setValue(max(20, min(300, int(round(float(cfx.get("gamma", 1.0)) * 100)))))
            self.fx_gain_sl.setValue(max(0, min(300, int(round(float(cfx.get("gain", 1.0)) * 100)))))
            self.fx_bw_blend_sl.setValue(max(0, min(100, int(round(float(cfx.get("bw_blend", 1.0)) * 100)))))
            self.fx_sepia_blend_sl.setValue(max(0, min(100, int(round(float(cfx.get("sepia_blend", 1.0)) * 100)))))
            self.fx_invert_blend_sl.setValue(max(0, min(100, int(round(float(cfx.get("invert_blend", 1.0)) * 100)))))
            self.fx_colorize_blend_sl.setValue(max(0, min(100, int(round(float(cfx.get("colorize_blend", 1.0)) * 100)))))
            self._sync_filter_labels()

            if is_text:
                self.text_edit.setPlainText(cue.text_content)
                self.font_size_spin.setValue(cue.font_size_pt)
                self.text_color_edit.setText(cue.text_color)
                self.align_combo.setCurrentText(cue.alignment)
            self._refresh_preview_cue()
        finally:
            self._updating = False

    def _current_surface(self) -> ProjectionSurface | None:
        if self._show is None:
            return None
        sid = self.surface_combo.currentData()
        return next((s for s in self._show.surfaces if s.id == sid), None)

    def _on_surface_selected(self) -> None:
        surf = self._current_surface()
        self.mesh_canvas.set_surface(surf)
        if surf is None:
            return
        self._updating = True
        try:
            screens_count = self.display_combo.count()
            if screens_count > 0 and surf.display_index >= screens_count:
                surf.display_index = 0
            d_idx = self.display_combo.findData(surf.display_index)
            if d_idx >= 0:
                self.display_combo.setCurrentIndex(d_idx)

            v = dict(default_vignette())
            v.update(surf.vignette or {})
            sides = v.get("sides") or {}
            self.vig_enable_chk.setChecked(bool(v.get("enabled", False)))
            v_style = str(v.get("style", "linear_sides"))
            if v_style == "radial_ellipse":
                v_style = "soft_oval"
            self.vig_style_combo.setCurrentText(v_style)
            self.vig_size_sl.setValue(int(round(float(v.get("size", 0.82)) * 100)))
            self.vig_width_sl.setValue(int(round(float(v.get("width_scale", 1.0)) * 100)))
            self.vig_height_sl.setValue(int(round(float(v.get("height_scale", 1.0)) * 100)))
            self.vig_depth_sl.setValue(int(round(float(v.get("depth", 0.85)) * 100)))
            self.vig_soft_sl.setValue(int(round(float(v.get("softness", 0.35)) * 100)))
            self.vig_left_sl.setValue(int(round(float(sides.get("left", 0.15)) * 100)))
            self.vig_right_sl.setValue(int(round(float(sides.get("right", 0.15)) * 100)))
            self.vig_top_sl.setValue(int(round(float(sides.get("top", 0.15)) * 100)))
            self.vig_bot_sl.setValue(int(round(float(sides.get("bottom", 0.15)) * 100)))
            for sl, lbl in self._vig_labels.items():
                lbl.setText(f"{sl.value()}%")
        finally:
            self._updating = False

    def _rename_surface_inline(self) -> None:
        if not self._show:
            return
        idx = self.surface_combo.currentIndex()
        if idx < 0:
            return
        sid = self.surface_combo.itemData(idx)
        surf = next((s for s in self._show.surfaces if s.id == sid), None)
        if surf is None:
            return
        raw = self.surface_combo.currentText().strip()
        suffix = f" ({surf.grid_rows}x{surf.grid_cols})"
        cleaned = raw[:-len(suffix)].strip() if raw.endswith(suffix) else raw
        if not cleaned or cleaned == surf.name:
            self.surface_combo.setEditText(f"{surf.name}{suffix}")
            return
        surf.name = cleaned
        self.surface_combo.setItemText(idx, f"{surf.name}{suffix}")
        self.surface_combo.setEditText(f"{surf.name}{suffix}")
        self.show_modified.emit()

    def _on_display_combo_changed(self) -> None:
        if self._updating:
            return
        surf = self._current_surface()
        idx = self.current_display_index()
        self.preview_widget.set_display_index(idx)
        screens = QGuiApplication.screens()
        if 0 <= idx < len(screens):
            g = screens[idx].geometry()
            if g.height() > 0:
                self.mesh_canvas.set_aspect_ratio(g.width() / g.height())
        if surf is not None:
            surf.display_index = idx
            self.show_modified.emit()
        self.output_display_changed.emit(idx)

    def _on_surface_props_changed(self) -> None:
        if self._updating:
            return
        surf = self._current_surface()
        if surf is None:
            return
        surf.display_index = self.current_display_index()
        self.show_modified.emit()

    def _on_vignette_changed(self) -> None:
        if self._updating:
            return
        surf = self._current_surface()
        if surf is None:
            return
        surf.vignette = {
            "enabled": self.vig_enable_chk.isChecked(),
            "style": self.vig_style_combo.currentText(),
            "size": self.vig_size_sl.value() / 100.0,
            "width_scale": self.vig_width_sl.value() / 100.0,
            "height_scale": self.vig_height_sl.value() / 100.0,
            "depth": self.vig_depth_sl.value() / 100.0,
            "softness": self.vig_soft_sl.value() / 100.0,
            "sides": {
                "left": self.vig_left_sl.value() / 100.0,
                "right": self.vig_right_sl.value() / 100.0,
                "top": self.vig_top_sl.value() / 100.0,
                "bottom": self.vig_bot_sl.value() / 100.0,
            },
        }
        for sl, lbl in self._vig_labels.items():
            lbl.setText(f"{sl.value()}%")
        self.preview_widget.update()
        self.show_modified.emit()

    def _subdivide(self, dr: int, dc: int) -> None:
        surf = self._current_surface()
        if surf is None:
            return
        surf.grid_rows = max(2, surf.grid_rows + dr)
        surf.grid_cols = max(2, surf.grid_cols + dc)
        surf.control_points = subdivide_grid_axis(surf.control_points, surf.grid_rows, surf.grid_cols)
        self.mesh_canvas.update()
        self.show_modified.emit()

    def _reset_2x2(self) -> None:
        surf = self._current_surface()
        if surf is None:
            return
        surf.grid_rows = 2
        surf.grid_cols = 2
        surf.control_points = [
            [{"x": 0.0, "y": 0.0, "u": 0.0, "v": 0.0}, {"x": 1.0, "y": 0.0, "u": 1.0, "v": 0.0}],
            [{"x": 0.0, "y": 1.0, "u": 0.0, "v": 1.0}, {"x": 1.0, "y": 1.0, "u": 1.0, "v": 1.0}],
        ]
        self.mesh_canvas.update()
        self.show_modified.emit()

    def _browse_video(self) -> None:
        if isinstance(self._cue, ImageCue):
            path, _ = QFileDialog.getOpenFileName(
                self, "Select Image File", "", "Images (*.png *.jpg *.jpeg *.webp *.bmp *.tif *.tiff)"
            )
            if path:
                self._apply_image_path(self._cue, path)
            return

        if not isinstance(self._cue, VideoCue):
            return
        path, _ = QFileDialog.getOpenFileName(
            self, "Select Video File", "", "Video (*.mp4 *.mov *.mkv *.avi *.webm *.m4v *.hevc *.h265)"
        )
        if path:
            self.video_file_chosen.emit(self._cue, path)

    def _on_media_dropped_on_button(self, path_str: str) -> None:
        kind = classify_media_extension(path_str)
        if isinstance(self._cue, ImageCue) and kind == "image":
            self._apply_image_path(self._cue, path_str)
        elif isinstance(self._cue, VideoCue) and kind == "video":
            self.video_file_chosen.emit(self._cue, path_str)

    def _apply_image_path(self, cue: ImageCue, path_str: str) -> None:
        if self._project_root:
            cue.file_path = make_relative_media_path(path_str, self._project_root)
        else:
            cue.file_path = path_str
        cue.name = Path(path_str).stem
        self.image_file_chosen.emit(cue, path_str)
        self.show_modified.emit()

    def _request_reencode(self) -> None:
        if isinstance(self._cue, VideoCue):
            self.reencode_requested.emit(self._cue)

    def _sync_dot_spins(self, r: int | None = None, c: int | None = None) -> None:
        surf = self._current_surface()
        if surf is None or not surf.control_points:
            return
        if r is None or c is None:
            rc = self.mesh_canvas._selected_rc or (0, 0)
            r, c = rc
        r = max(0, min(r, len(surf.control_points) - 1))
        c = max(0, min(c, len(surf.control_points[r]) - 1))
        self.mesh_canvas._selected_rc = (r, c)
        pt = surf.control_points[r][c]
        self.dot_coord_lbl.setText(f"Dot ({r},{c}):")
        self.dot_x_spin.blockSignals(True)
        self.dot_y_spin.blockSignals(True)
        self.dot_x_spin.setValue(float(pt["x"]))
        self.dot_y_spin.setValue(float(pt["y"]))
        self.dot_x_spin.blockSignals(False)
        self.dot_y_spin.blockSignals(False)

    def _on_dot_spin_changed(self) -> None:
        if self._updating:
            return
        surf = self._current_surface()
        rc = self.mesh_canvas._selected_rc
        if surf is None or rc is None:
            return
        r, c = rc
        if 0 <= r < len(surf.control_points) and 0 <= c < len(surf.control_points[r]):
            surf.control_points[r][c]["x"] = float(self.dot_x_spin.value())
            surf.control_points[r][c]["y"] = float(self.dot_y_spin.value())
            self.mesh_canvas.update()
            self.preview_widget.update()
            self.show_modified.emit()

    def _reset_selected_dot(self) -> None:
        surf = self._current_surface()
        rc = self.mesh_canvas._selected_rc
        if surf is None or rc is None or not surf.control_points:
            return
        r, c = rc
        rows = len(surf.control_points)
        if not (0 <= r < rows):
            return
        cols = len(surf.control_points[r])
        if not (0 <= c < cols):
            return
        surf.control_points[r][c]["x"] = c / max(1, cols - 1)
        surf.control_points[r][c]["y"] = r / max(1, rows - 1)
        self._sync_dot_spins(r, c)
        self.mesh_canvas.update()
        self.preview_widget.update()
        self.show_modified.emit()

    def _on_mesh_changed(self) -> None:
        self._sync_dot_spins()
        self.preview_widget.update()
        self.show_modified.emit()

    def _on_preview_scrub_changed(self, val: int) -> None:
        if self._updating or self._cue is None:
            return
        dur = max(1, int(getattr(self._cue, "duration_ms", 0) or 10000))
        pos_ms = (val / 1000.0) * dur
        self.preview_scrub_lbl.setText(f"{pos_ms / 1000.0:.1f}s")
        self.preview_widget.set_preview_cue(self._cue, self._project_root, scrub_pos_ms=pos_ms)

    def _refresh_preview_cue(self) -> None:
        if self._cue is None:
            self.preview_widget.set_preview_cue(None)
            return
        dur = max(1, int(getattr(self._cue, "duration_ms", 0) or 10000))
        pos_ms = (self.preview_scrub_sl.value() / 1000.0) * dur if isinstance(self._cue, VideoCue) else 0.0
        self.preview_widget.set_preview_cue(self._cue, self._project_root, scrub_pos_ms=pos_ms)

    def _sync_transform_labels(self) -> None:
        self.opacity_lbl.setText(f"{self.opacity_slider.value()}%")
        self.trans_x_lbl.setText(f"{self.trans_x_sl.value()}%")
        self.trans_y_lbl.setText(f"{self.trans_y_sl.value()}%")
        self.scale_x_lbl.setText(f"{self.scale_x_sl.value()}%")
        self.scale_y_lbl.setText(f"{self.scale_y_sl.value()}%")
        self.rotate_lbl.setText(f"{self.rotate_sl.value()}°")
        self.crop_top_lbl.setText(f"{self.crop_top_sl.value()}%")
        self.crop_bot_lbl.setText(f"{self.crop_bot_sl.value()}%")
        self.crop_left_lbl.setText(f"{self.crop_left_sl.value()}%")
        self.crop_right_lbl.setText(f"{self.crop_right_sl.value()}%")

    def _sync_filter_labels(self) -> None:
        self.fx_bright_lbl.setText(f"{self.fx_bright_sl.value():+d}%")
        self.fx_contrast_lbl.setText(f"{self.fx_contrast_sl.value()}%")
        self.fx_gamma_lbl.setText(f"{self.fx_gamma_sl.value() / 100.0:.2f}")
        self.fx_gain_lbl.setText(f"{self.fx_gain_sl.value()}%")
        self.fx_bw_blend_lbl.setText(f"{self.fx_bw_blend_sl.value()}%")
        self.fx_sepia_blend_lbl.setText(f"{self.fx_sepia_blend_sl.value()}%")
        self.fx_invert_blend_lbl.setText(f"{self.fx_invert_blend_sl.value()}%")
        self.fx_colorize_blend_lbl.setText(f"{self.fx_colorize_blend_sl.value()}%")

    def _pick_colorize_tint(self) -> None:
        prev_hex = self._fx_colorize_hex
        prev_checked = self.fx_colorize_chk.isChecked()

        def _apply(col: QColor) -> None:
            if not col.isValid():
                return
            self._fx_colorize_hex = col.name()
            self.fx_colorize_btn.setStyleSheet(f"background-color: {self._fx_colorize_hex}; color: #000000;")
            if not self.fx_colorize_chk.isChecked():
                self.fx_colorize_chk.setChecked(True)
            else:
                self._on_cue_props_changed()

        dlg = QColorDialog(QColor(prev_hex), self)
        dlg.setWindowTitle("Select Colorize Tint")
        dlg.currentColorChanged.connect(_apply)
        if dlg.exec() != QColorDialog.Accepted:
            self._fx_colorize_hex = prev_hex
            self.fx_colorize_btn.setStyleSheet(f"background-color: {prev_hex}; color: #000000;")
            self.fx_colorize_chk.setChecked(prev_checked)
            self._on_cue_props_changed()

    def _reset_color_filters(self) -> None:
        self._updating = True
        try:
            self.fx_bw_chk.setChecked(False)
            self.fx_sepia_chk.setChecked(False)
            self.fx_invert_chk.setChecked(False)
            self.fx_colorize_chk.setChecked(False)
            self._fx_colorize_hex = "#FF9900"
            self.fx_colorize_btn.setStyleSheet(f"background-color: {self._fx_colorize_hex}; color: #000000;")
            self.fx_bright_sl.setValue(0)
            self.fx_contrast_sl.setValue(100)
            self.fx_gamma_sl.setValue(100)
            self.fx_gain_sl.setValue(100)
            self.fx_bw_blend_sl.setValue(100)
            self.fx_sepia_blend_sl.setValue(100)
            self.fx_invert_blend_sl.setValue(100)
            self.fx_colorize_blend_sl.setValue(100)
        finally:
            self._updating = False
        self._on_cue_props_changed()

    def _parse_sec_text(self, edit: QLineEdit) -> int:
        try:
            sec = max(0.0, min(60.0, float(edit.text().strip() or "0")))
        except ValueError:
            sec = 0.0
        return int(round(sec * 1000.0))

    def _on_lock_ratio_toggled(self, checked: bool) -> None:
        if checked:
            self._locked_ratio = max(0.05, self.scale_y_sl.value() / max(10, self.scale_x_sl.value()))
        self._on_cue_props_changed()

    def _on_scale_x_changed(self, val: int) -> None:
        if self._updating:
            return
        if self.lock_ratio_chk.isChecked():
            new_y = max(10, min(300, int(round(val * self._locked_ratio))))
            self.scale_y_sl.blockSignals(True)
            self.scale_y_sl.setValue(new_y)
            self.scale_y_sl.blockSignals(False)
        self._on_cue_props_changed()

    def _on_scale_y_changed(self, val: int) -> None:
        if self._updating:
            return
        if self.lock_ratio_chk.isChecked():
            new_x = max(10, min(300, int(round(val / max(0.05, self._locked_ratio)))))
            self.scale_x_sl.blockSignals(True)
            self.scale_x_sl.setValue(new_x)
            self.scale_x_sl.blockSignals(False)
        self._on_cue_props_changed()

    def _sync_global_transform_ui(self) -> None:
        if self._show is None:
            return
        gx = getattr(self._show.settings, "global_video_transform", None) or {}
        self._updating = True
        try:
            self.g_trans_x_sl.setValue(max(-100, min(100, int(round(float(gx.get("translate_x", 0.0)) * 100)))))
            self.g_trans_y_sl.setValue(max(-100, min(100, int(round(float(gx.get("translate_y", 0.0)) * 100)))))
            gsx = max(10, min(300, int(round(float(gx.get("scale_x", 1.0)) * 100))))
            gsy = max(10, min(300, int(round(float(gx.get("scale_y", 1.0)) * 100))))
            self.g_scale_x_sl.setValue(gsx)
            self.g_scale_y_sl.setValue(gsy)
            self.g_rotate_sl.setValue(max(-180, min(180, int(round(float(gx.get("rotation_deg", 0.0)))))))
            self.g_flip_h_chk.setChecked(bool(gx.get("flip_h", False)))
            self.g_flip_v_chk.setChecked(bool(gx.get("flip_v", False)))
            self.g_crop_top_sl.setValue(max(0, min(48, int(round(float(gx.get("crop_top", 0.0)) * 100)))))
            self.g_crop_bot_sl.setValue(max(0, min(48, int(round(float(gx.get("crop_bottom", 0.0)) * 100)))))
            self.g_crop_left_sl.setValue(max(0, min(48, int(round(float(gx.get("crop_left", 0.0)) * 100)))))
            self.g_crop_right_sl.setValue(max(0, min(48, int(round(float(gx.get("crop_right", 0.0)) * 100)))))
            self._g_locked_ratio = max(0.05, gsy / max(10, gsx))
            self._sync_global_xform_labels()
        finally:
            self._updating = False

    def _sync_global_xform_labels(self) -> None:
        self.g_trans_x_lbl.setText(f"{self.g_trans_x_sl.value()}%")
        self.g_trans_y_lbl.setText(f"{self.g_trans_y_sl.value()}%")
        self.g_scale_x_lbl.setText(f"{self.g_scale_x_sl.value()}%")
        self.g_scale_y_lbl.setText(f"{self.g_scale_y_sl.value()}%")
        self.g_rotate_lbl.setText(f"{self.g_rotate_sl.value()}°")
        self.g_crop_top_lbl.setText(f"{self.g_crop_top_sl.value()}%")
        self.g_crop_bot_lbl.setText(f"{self.g_crop_bot_sl.value()}%")
        self.g_crop_left_lbl.setText(f"{self.g_crop_left_sl.value()}%")
        self.g_crop_right_lbl.setText(f"{self.g_crop_right_sl.value()}%")

    def _on_g_lock_ratio_toggled(self, checked: bool) -> None:
        if checked:
            self._g_locked_ratio = max(0.05, self.g_scale_y_sl.value() / max(10, self.g_scale_x_sl.value()))

    def _on_g_scale_x_changed(self, val: int) -> None:
        if not self._updating and self.g_lock_ratio_chk.isChecked():
            new_y = max(10, min(300, int(round(val * getattr(self, "_g_locked_ratio", 1.0)))))
            self.g_scale_y_sl.blockSignals(True)
            self.g_scale_y_sl.setValue(new_y)
            self.g_scale_y_sl.blockSignals(False)
        self._apply_global_transform()

    def _on_g_scale_y_changed(self, val: int) -> None:
        if not self._updating and self.g_lock_ratio_chk.isChecked():
            new_x = max(10, min(300, int(round(val / max(0.05, getattr(self, "_g_locked_ratio", 1.0))))))
            self.g_scale_x_sl.blockSignals(True)
            self.g_scale_x_sl.setValue(new_x)
            self.g_scale_x_sl.blockSignals(False)
        self._apply_global_transform()

    def _reset_global_transform(self) -> None:
        self._updating = True
        try:
            self._g_locked_ratio = 1.0
            self.g_trans_x_sl.setValue(0)
            self.g_trans_y_sl.setValue(0)
            self.g_scale_x_sl.setValue(100)
            self.g_scale_y_sl.setValue(100)
            self.g_rotate_sl.setValue(0)
            self.g_flip_h_chk.setChecked(False)
            self.g_flip_v_chk.setChecked(False)
            self.g_crop_top_sl.setValue(0)
            self.g_crop_bot_sl.setValue(0)
            self.g_crop_left_sl.setValue(0)
            self.g_crop_right_sl.setValue(0)
        finally:
            self._updating = False
        self._apply_global_transform()

    def _apply_global_transform(self) -> None:
        self._sync_global_xform_labels()
        if self._updating or self._show is None:
            return
        self._show.settings.global_video_transform = {
            "scale_x": self.g_scale_x_sl.value() / 100.0,
            "scale_y": self.g_scale_y_sl.value() / 100.0,
            "rotation_deg": float(self.g_rotate_sl.value()),
            "flip_h": self.g_flip_h_chk.isChecked(),
            "flip_v": self.g_flip_v_chk.isChecked(),
            "crop_top": self.g_crop_top_sl.value() / 100.0,
            "crop_bottom": self.g_crop_bot_sl.value() / 100.0,
            "crop_left": self.g_crop_left_sl.value() / 100.0,
            "crop_right": self.g_crop_right_sl.value() / 100.0,
            "translate_x": self.g_trans_x_sl.value() / 100.0,
            "translate_y": self.g_trans_y_sl.value() / 100.0,
        }
        self._refresh_preview_cue()
        self.show_modified.emit()

    def _sync_global_filters_ui(self) -> None:
        if self._show is None:
            return
        gfx = getattr(self._show.settings, "global_color_fx", None) or {}
        self._updating = True
        try:
            self.g_fx_bw_chk.setChecked(bool(gfx.get("bw", False)))
            self.g_fx_sepia_chk.setChecked(bool(gfx.get("sepia", False)))
            self.g_fx_invert_chk.setChecked(bool(gfx.get("invert", False)))
            self.g_fx_colorize_chk.setChecked(bool(gfx.get("colorize", False)))
            self._g_fx_colorize_hex = str(gfx.get("colorize_color") or "#FF9900")
            self.g_fx_colorize_btn.setStyleSheet(f"background-color: {self._g_fx_colorize_hex}; color: #000000;")
            self.g_fx_bright_sl.setValue(max(-100, min(100, int(round(float(gfx.get("brightness", 0.0)) * 100)))))
            self.g_fx_contrast_sl.setValue(max(0, min(300, int(round(float(gfx.get("contrast", 1.0)) * 100)))))
            self.g_fx_gamma_sl.setValue(max(20, min(300, int(round(float(gfx.get("gamma", 1.0)) * 100)))))
            self.g_fx_gain_sl.setValue(max(0, min(300, int(round(float(gfx.get("gain", 1.0)) * 100)))))
            self.g_fx_bw_blend_sl.setValue(max(0, min(100, int(round(float(gfx.get("bw_blend", 1.0)) * 100)))))
            self.g_fx_sepia_blend_sl.setValue(max(0, min(100, int(round(float(gfx.get("sepia_blend", 1.0)) * 100)))))
            self.g_fx_invert_blend_sl.setValue(max(0, min(100, int(round(float(gfx.get("invert_blend", 1.0)) * 100)))))
            self.g_fx_colorize_blend_sl.setValue(max(0, min(100, int(round(float(gfx.get("colorize_blend", 1.0)) * 100)))))
            self._sync_global_filter_labels()
        finally:
            self._updating = False

    def _sync_global_filter_labels(self) -> None:
        self.g_fx_bright_lbl.setText(f"{self.g_fx_bright_sl.value():+d}%")
        self.g_fx_contrast_lbl.setText(f"{self.g_fx_contrast_sl.value()}%")
        self.g_fx_gamma_lbl.setText(f"{self.g_fx_gamma_sl.value() / 100.0:.2f}")
        self.g_fx_gain_lbl.setText(f"{self.g_fx_gain_sl.value()}%")
        self.g_fx_bw_blend_lbl.setText(f"{self.g_fx_bw_blend_sl.value()}%")
        self.g_fx_sepia_blend_lbl.setText(f"{self.g_fx_sepia_blend_sl.value()}%")
        self.g_fx_invert_blend_lbl.setText(f"{self.g_fx_invert_blend_sl.value()}%")
        self.g_fx_colorize_blend_lbl.setText(f"{self.g_fx_colorize_blend_sl.value()}%")

    def _pick_global_colorize_tint(self) -> None:
        prev_hex = self._g_fx_colorize_hex
        prev_checked = self.g_fx_colorize_chk.isChecked()

        def _apply(col: QColor) -> None:
            if not col.isValid():
                return
            self._g_fx_colorize_hex = col.name()
            self.g_fx_colorize_btn.setStyleSheet(f"background-color: {self._g_fx_colorize_hex}; color: #000000;")
            if not self.g_fx_colorize_chk.isChecked():
                self.g_fx_colorize_chk.setChecked(True)
            else:
                self._apply_global_filters()

        dlg = QColorDialog(QColor(prev_hex), self)
        dlg.setWindowTitle("Select Global Colorize Tint")
        dlg.currentColorChanged.connect(_apply)
        if dlg.exec() != QColorDialog.Accepted:
            self._g_fx_colorize_hex = prev_hex
            self.g_fx_colorize_btn.setStyleSheet(f"background-color: {prev_hex}; color: #000000;")
            self.g_fx_colorize_chk.setChecked(prev_checked)
            self._apply_global_filters()

    def _reset_global_filters(self) -> None:
        self._updating = True
        try:
            self.g_fx_bw_chk.setChecked(False)
            self.g_fx_sepia_chk.setChecked(False)
            self.g_fx_invert_chk.setChecked(False)
            self.g_fx_colorize_chk.setChecked(False)
            self._g_fx_colorize_hex = "#FF9900"
            self.g_fx_colorize_btn.setStyleSheet(f"background-color: {self._g_fx_colorize_hex}; color: #000000;")
            self.g_fx_bright_sl.setValue(0)
            self.g_fx_contrast_sl.setValue(100)
            self.g_fx_gamma_sl.setValue(100)
            self.g_fx_gain_sl.setValue(100)
            self.g_fx_bw_blend_sl.setValue(100)
            self.g_fx_sepia_blend_sl.setValue(100)
            self.g_fx_invert_blend_sl.setValue(100)
            self.g_fx_colorize_blend_sl.setValue(100)
        finally:
            self._updating = False
        self._apply_global_filters()

    def _apply_global_filters(self) -> None:
        self._sync_global_filter_labels()
        if self._updating or self._show is None:
            return
        self._show.settings.global_color_fx = {
            "bw": self.g_fx_bw_chk.isChecked(),
            "sepia": self.g_fx_sepia_chk.isChecked(),
            "invert": self.g_fx_invert_chk.isChecked(),
            "colorize": self.g_fx_colorize_chk.isChecked(),
            "colorize_color": self._g_fx_colorize_hex,
            "brightness": self.g_fx_bright_sl.value() / 100.0,
            "contrast": self.g_fx_contrast_sl.value() / 100.0,
            "gamma": self.g_fx_gamma_sl.value() / 100.0,
            "gain": self.g_fx_gain_sl.value() / 100.0,
            "bw_blend": self.g_fx_bw_blend_sl.value() / 100.0,
            "sepia_blend": self.g_fx_sepia_blend_sl.value() / 100.0,
            "invert_blend": self.g_fx_invert_blend_sl.value() / 100.0,
            "colorize_blend": self.g_fx_colorize_blend_sl.value() / 100.0,
        }
        self._refresh_preview_cue()
        self.show_modified.emit()

    def _reset_transforms(self) -> None:
        self._updating = True
        try:
            self._locked_ratio = 1.0
            self.trans_x_sl.setValue(0)
            self.trans_y_sl.setValue(0)
            self.scale_x_sl.setValue(100)
            self.scale_y_sl.setValue(100)
            self.rotate_sl.setValue(0)
            self.flip_h_chk.setChecked(False)
            self.flip_v_chk.setChecked(False)
            self.crop_top_sl.setValue(0)
            self.crop_bot_sl.setValue(0)
            self.crop_left_sl.setValue(0)
            self.crop_right_sl.setValue(0)
            self._sync_transform_labels()
        finally:
            self._updating = False
        self._on_cue_props_changed()

    def _on_cue_props_changed(self) -> None:
        self._sync_transform_labels()
        self._sync_filter_labels()
        if self._updating or self._cue is None:
            return
        sid = self.surface_combo.currentData()
        if sid:
            self._cue.surface_id = sid
        self._cue.opacity = self.opacity_slider.value() / 100.0
        self._cue.fade_in_ms = self._parse_sec_text(self.fade_in_edit)
        self._cue.fade_out_ms = self._parse_sec_text(self.fade_out_edit)
        self._cue.blend_mode = self.blend_combo.currentText()
        self._cue.z_order = self.z_order_spin.value()
        self._cue.display_mode = str(self.display_mode_combo.currentData() or "auto")
        self._cue.lock_aspect_ratio = self.lock_ratio_chk.isChecked()
        if hasattr(self._cue, "bypass_global"):
            self._cue.bypass_global = self.bypass_global_chk.isChecked()
        self._cue.translate_x = self.trans_x_sl.value() / 100.0
        self._cue.translate_y = self.trans_y_sl.value() / 100.0
        self._cue.scale_x = self.scale_x_sl.value() / 100.0
        self._cue.scale_y = self.scale_y_sl.value() / 100.0
        self._cue.rotation_deg = float(self.rotate_sl.value())
        self._cue.flip_h = self.flip_h_chk.isChecked()
        self._cue.flip_v = self.flip_v_chk.isChecked()
        self._cue.crop_top = self.crop_top_sl.value() / 100.0
        self._cue.crop_bottom = self.crop_bot_sl.value() / 100.0
        self._cue.crop_left = self.crop_left_sl.value() / 100.0
        self._cue.crop_right = self.crop_right_sl.value() / 100.0
        if hasattr(self._cue, "color_fx"):
            self._cue.color_fx = {
                "bw": self.fx_bw_chk.isChecked(),
                "sepia": self.fx_sepia_chk.isChecked(),
                "invert": self.fx_invert_chk.isChecked(),
                "colorize": self.fx_colorize_chk.isChecked(),
                "colorize_color": self._fx_colorize_hex,
                "brightness": self.fx_bright_sl.value() / 100.0,
                "contrast": self.fx_contrast_sl.value() / 100.0,
                "gamma": self.fx_gamma_sl.value() / 100.0,
                "gain": self.fx_gain_sl.value() / 100.0,
                "bw_blend": self.fx_bw_blend_sl.value() / 100.0,
                "sepia_blend": self.fx_sepia_blend_sl.value() / 100.0,
                "invert_blend": self.fx_invert_blend_sl.value() / 100.0,
                "colorize_blend": self.fx_colorize_blend_sl.value() / 100.0,
            }

        if isinstance(self._cue, TextCue):
            self._cue.text_content = self.text_edit.toPlainText()
            self._cue.font_size_pt = self.font_size_spin.value()
            self._cue.text_color = self.text_color_edit.text().strip() or "#FFFFFFFF"
            self._cue.alignment = self.align_combo.currentText()

        self._manager.update_live_cue(self._cue)
        self._refresh_preview_cue()
        self.show_modified.emit()

    def _sync_global_filters_ui(self) -> None:
        if self._show is None:
            return
        gfx = getattr(self._show.settings, "global_color_fx", None) or {}
        self._updating = True
        try:
            self.g_fx_bw_chk.setChecked(bool(gfx.get("bw", False)))
            self.g_fx_sepia_chk.setChecked(bool(gfx.get("sepia", False)))
            self.g_fx_invert_chk.setChecked(bool(gfx.get("invert", False)))
            self.g_fx_colorize_chk.setChecked(bool(gfx.get("colorize", False)))
            self._g_fx_colorize_hex = str(gfx.get("colorize_color") or "#FF9900")
            self.g_fx_colorize_btn.setStyleSheet(f"background-color: {self._g_fx_colorize_hex}; color: #000000;")
            self.g_fx_bright_sl.setValue(max(-100, min(100, int(round(float(gfx.get("brightness", 0.0)) * 100)))))
            self.g_fx_contrast_sl.setValue(max(0, min(300, int(round(float(gfx.get("contrast", 1.0)) * 100)))))
            self.g_fx_gamma_sl.setValue(max(20, min(300, int(round(float(gfx.get("gamma", 1.0)) * 100)))))
            self.g_fx_gain_sl.setValue(max(0, min(300, int(round(float(gfx.get("gain", 1.0)) * 100)))))
            self.g_fx_bw_blend_sl.setValue(max(0, min(100, int(round(float(gfx.get("bw_blend", 1.0)) * 100)))))
            self.g_fx_sepia_blend_sl.setValue(max(0, min(100, int(round(float(gfx.get("sepia_blend", 1.0)) * 100)))))
            self.g_fx_invert_blend_sl.setValue(max(0, min(100, int(round(float(gfx.get("invert_blend", 1.0)) * 100)))))
            self.g_fx_colorize_blend_sl.setValue(max(0, min(100, int(round(float(gfx.get("colorize_blend", 1.0)) * 100)))))
            self._sync_global_filter_labels()
        finally:
            self._updating = False

    def _sync_global_filter_labels(self) -> None:
        self.g_fx_bright_lbl.setText(f"{self.g_fx_bright_sl.value():+d}%")
        self.g_fx_contrast_lbl.setText(f"{self.g_fx_contrast_sl.value()}%")
        self.g_fx_gamma_lbl.setText(f"{self.g_fx_gamma_sl.value() / 100.0:.2f}")
        self.g_fx_gain_lbl.setText(f"{self.g_fx_gain_sl.value()}%")
        self.g_fx_bw_blend_lbl.setText(f"{self.g_fx_bw_blend_sl.value()}%")
        self.g_fx_sepia_blend_lbl.setText(f"{self.g_fx_sepia_blend_sl.value()}%")
        self.g_fx_invert_blend_lbl.setText(f"{self.g_fx_invert_blend_sl.value()}%")
        self.g_fx_colorize_blend_lbl.setText(f"{self.g_fx_colorize_blend_sl.value()}%")

    def _pick_global_colorize_tint(self) -> None:
        prev_hex = self._g_fx_colorize_hex
        prev_checked = self.g_fx_colorize_chk.isChecked()

        def _apply(col: QColor) -> None:
            if not col.isValid():
                return
            self._g_fx_colorize_hex = col.name()
            self.g_fx_colorize_btn.setStyleSheet(f"background-color: {self._g_fx_colorize_hex}; color: #000000;")
            if not self.g_fx_colorize_chk.isChecked():
                self.g_fx_colorize_chk.setChecked(True)
            else:
                self._apply_global_filters()

        dlg = QColorDialog(QColor(prev_hex), self)
        dlg.setWindowTitle("Select Global Colorize Tint")
        dlg.currentColorChanged.connect(_apply)
        if dlg.exec() != QColorDialog.Accepted:
            self._g_fx_colorize_hex = prev_hex
            self.g_fx_colorize_btn.setStyleSheet(f"background-color: {prev_hex}; color: #000000;")
            self.g_fx_colorize_chk.setChecked(prev_checked)
            self._apply_global_filters()

    def _reset_global_filters(self) -> None:
        self._updating = True
        try:
            self.g_fx_bw_chk.setChecked(False)
            self.g_fx_sepia_chk.setChecked(False)
            self.g_fx_invert_chk.setChecked(False)
            self.g_fx_colorize_chk.setChecked(False)
            self._g_fx_colorize_hex = "#FF9900"
            self.g_fx_colorize_btn.setStyleSheet(f"background-color: {self._g_fx_colorize_hex}; color: #000000;")
            self.g_fx_bright_sl.setValue(0)
            self.g_fx_contrast_sl.setValue(100)
            self.g_fx_gamma_sl.setValue(100)
            self.g_fx_gain_sl.setValue(100)
            self.g_fx_bw_blend_sl.setValue(100)
            self.g_fx_sepia_blend_sl.setValue(100)
            self.g_fx_invert_blend_sl.setValue(100)
            self.g_fx_colorize_blend_sl.setValue(100)
        finally:
            self._updating = False
        self._apply_global_filters()

    def _apply_global_filters(self) -> None:
        self._sync_global_filter_labels()
        if self._updating or self._show is None:
            return
        self._show.settings.global_color_fx = {
            "bw": self.g_fx_bw_chk.isChecked(),
            "sepia": self.g_fx_sepia_chk.isChecked(),
            "invert": self.g_fx_invert_chk.isChecked(),
            "colorize": self.g_fx_colorize_chk.isChecked(),
            "colorize_color": self._g_fx_colorize_hex,
            "brightness": self.g_fx_bright_sl.value() / 100.0,
            "contrast": self.g_fx_contrast_sl.value() / 100.0,
            "gamma": self.g_fx_gamma_sl.value() / 100.0,
            "gain": self.g_fx_gain_sl.value() / 100.0,
            "bw_blend": self.g_fx_bw_blend_sl.value() / 100.0,
            "sepia_blend": self.g_fx_sepia_blend_sl.value() / 100.0,
            "invert_blend": self.g_fx_invert_blend_sl.value() / 100.0,
            "colorize_blend": self.g_fx_colorize_blend_sl.value() / 100.0,
        }
        self._refresh_preview_cue()
        self.show_modified.emit()
