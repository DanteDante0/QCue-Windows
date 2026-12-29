"""Lighting inspector: Custom fixture editor, intuitive Groups panel, HSV wheel, Extra DMX channels, and Stage Pad."""

from __future__ import annotations

import copy
import csv
import json
import math
from pathlib import Path
import re
from typing import Any
import uuid

from PySide6.QtCore import QItemSelectionModel, QPointF, QSettings, QStringListModel, Qt, QTimer, Signal
from PySide6.QtGui import QBrush, QColor, QConicalGradient, QFont, QFontMetrics, QPainter, QPen, QRadialGradient
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QCompleter,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSlider,
    QSpinBox,
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from core.artnet import (
    COLOR_INDEX_BY_ROLE,
    COLOR_ROLES,
    DIMMER_ROLES,
    PAN_TILT_ROLES,
    STANDARD_CHANNEL_ROLES,
    ArtNetEngine,
    hsv_to_rgbwauv,
)
from core.show_model import ChaseCue, ChasePreset, FadeCurve, FixtureGroup, LightCue, PatchedFixture, Show, StageZone
from ui.slider_utils import enable_right_click_reset, make_toggle_button


FIXTURE_TEMPLATES: dict[str, tuple[bool, list[tuple[str, str, int]]]] = {
    "RGB (No Dimmer - 3ch)": (True, [("red", "Red", 0), ("green", "Green", 0), ("blue", "Blue", 0)]),
    "RGB + Strobe + Sound Mode (5ch)": (
        True,
        [
            ("red", "Red", 0),
            ("green", "Green", 0),
            ("blue", "Blue", 0),
            ("strobe", "Strobe / Shutter", 0),
            ("sound_mode", "Sound Mode", 0),
        ],
    ),
    "Dimmer + RGB + Strobe + Auto/Sound (7ch)": (
        False,
        [
            ("dimmer", "Master Dimmer", 0),
            ("red", "Red", 0),
            ("green", "Green", 0),
            ("blue", "Blue", 0),
            ("strobe", "Strobe", 0),
            ("auto_mode", "Auto Program", 0),
            ("sound_mode", "Sound Active", 0),
        ],
    ),
    "Blank 1ch": (False, [("dimmer", "Dimmer", 0)]),
}


def _slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", text.strip().lower()).strip("_")
    return slug or f"custom_{uuid.uuid4().hex[:6]}"


_CH_COUNT_RE = re.compile(r"(?:\(\s*\d+\s*-?\s*ch\s*\)|\[\s*\d+\s*-?\s*ch\s*\]|\b\d+\s*-?\s*ch\b)", re.IGNORECASE)


def _strip_channel_count(name: str) -> str:
    """Remove any embedded '(Nch)' / '[Nch]' / 'Nch' / 'N-ch' token from a fixture profile label."""
    cleaned = _CH_COUNT_RE.sub("", name or "")
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip(" -–—·•,()[]")
    return cleaned.strip() or (name or "").strip()


def _format_profile_label(pid: str, pdata: dict[str, Any] | None) -> str:
    """Format fixture profile name suffixed with its actual channel count (without duplicates)."""
    if not pdata:
        return pid
    ch_count = len(pdata.get("channels") or []) or int(pdata.get("footprint") or 0)
    base = _strip_channel_count(str(pdata.get("name") or pid))
    return f"{base} ({ch_count}ch)" if ch_count > 0 else base


class FixtureProfileEditorDialog(QDialog):
    """Dialog to create or edit custom DMX fixture personalities and assign channels."""

    def __init__(
        self,
        existing_profile: dict[str, Any] | None = None,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Custom Fixture Profile Editor")
        self.resize(640, 480)
        self._editing_existing = existing_profile is not None

        root = QVBoxLayout(self)

        # Metadata form
        form = QFormLayout()
        self.name_edit = QLineEdit(_strip_channel_count(existing_profile.get("name", "")) if existing_profile else "")
        self.name_edit.setPlaceholderText("e.g. Chauvet SlimPAR RGB + Strobe/Sound")
        self.id_edit = QLineEdit(existing_profile.get("id", "") if existing_profile else "")
        self.id_edit.setPlaceholderText("auto-generated if blank")
        if self._editing_existing:
            self.id_edit.setReadOnly(True)

        tpl_row = QHBoxLayout()
        self.template_combo = QComboBox()
        self.template_combo.addItems(list(FIXTURE_TEMPLATES.keys()))
        self.apply_tpl_btn = QPushButton("Load Template")
        tpl_row.addWidget(self.template_combo, 1)
        tpl_row.addWidget(self.apply_tpl_btn)

        form.addRow("Fixture Name:", self.name_edit)
        form.addRow("Profile ID:", self.id_edit)
        if not self._editing_existing:
            form.addRow("Starter Template:", tpl_row)
        root.addLayout(form)

        # Channel Assignment Table
        ch_bar = QHBoxLayout()
        ch_bar.addWidget(QLabel("DMX Channel Assignments (Offset Order):"))
        ch_bar.addStretch(1)
        self.add_ch_btn = QPushButton("+ Add Channel")
        self.del_ch_btn = QPushButton("- Remove")
        self.up_ch_btn = QPushButton("Up")
        self.down_ch_btn = QPushButton("Down")
        for b in (self.add_ch_btn, self.del_ch_btn, self.up_ch_btn, self.down_ch_btn):
            ch_bar.addWidget(b)
        root.addLayout(ch_bar)

        self.ch_table = QTableWidget(0, 4)
        self.ch_table.setHorizontalHeaderLabels(["DMX Ch", "Role", "Channel Label", "Default (0-255)"])
        self.ch_table.verticalHeader().setVisible(False)
        self.ch_table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.ch_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.ch_table.setSelectionMode(QTableWidget.SingleSelection)
        root.addWidget(self.ch_table, 1)

        self.save_as_new = False
        self._original_id = str(existing_profile.get("id", "")) if existing_profile else ""
        self._existing_ids: set[str] = set()

        btns = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        self.save_as_new_btn = QPushButton("Save as New Profile")
        self.save_as_new_btn.setToolTip("Create a brand-new fixture profile without overwriting the current one")
        btns.addButton(self.save_as_new_btn, QDialogButtonBox.ActionRole)
        self.save_as_new_btn.clicked.connect(self._on_save_as_new)
        btns.accepted.connect(self._on_accept)
        btns.rejected.connect(self.reject)
        root.addWidget(btns)

        self.add_ch_btn.clicked.connect(lambda: self.append_channel("raw", "Custom Channel", 0))
        self.del_ch_btn.clicked.connect(self._remove_selected_channel)
        self.up_ch_btn.clicked.connect(lambda: self._move_selected_channel(-1))
        self.down_ch_btn.clicked.connect(lambda: self._move_selected_channel(1))
        self.apply_tpl_btn.clicked.connect(self._apply_template)
        self.name_edit.textChanged.connect(self._auto_fill_id)

        if existing_profile:
            for ch in sorted(existing_profile.get("channels", []), key=lambda c: int(c.get("offset", 0))):
                self.append_channel(
                    str(ch.get("role", "raw")),
                    str(ch.get("label", "Channel")),
                    int(ch.get("default", 0)),
                )
        else:
            self._apply_template()

    def _auto_fill_id(self, text: str) -> None:
        if not self._editing_existing and not self.id_edit.isModified():
            self.id_edit.setText(_slugify(text))

    def _apply_template(self) -> None:
        name = self.template_combo.currentText()
        _vdim, chans = FIXTURE_TEMPLATES[name]
        self.ch_table.setRowCount(0)
        for role, label, dval in chans:
            self.append_channel(role, label, dval)

    def append_channel(self, role: str = "raw", label: str = "Channel", default_val: int = 0) -> None:
        row = self.ch_table.rowCount()
        self.ch_table.insertRow(row)

        ch_item = QTableWidgetItem(f"Ch {row + 1}")
        ch_item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
        self.ch_table.setItem(row, 0, ch_item)

        role_combo = QComboBox()
        role_combo.addItems(STANDARD_CHANNEL_ROLES)
        idx = role_combo.findText(role)
        if idx < 0:
            role_combo.addItem(role)
            idx = role_combo.count() - 1
        role_combo.setCurrentIndex(idx)
        self.ch_table.setCellWidget(row, 1, role_combo)

        self.ch_table.setItem(row, 2, QTableWidgetItem(label))

        def_spin = QSpinBox()
        def_spin.setRange(0, 255)
        def_spin.setValue(max(0, min(255, int(default_val))))
        self.ch_table.setCellWidget(row, 3, def_spin)

        role_combo.currentTextChanged.connect(
            lambda new_role, cb=role_combo: self._on_role_changed_combo(cb, new_role)
        )

    def _on_role_changed_combo(self, combo: QComboBox, new_role: str) -> None:
        row = self.ch_table.indexAt(combo.pos()).row()
        if row >= 0:
            self._on_role_changed(row, new_role)

    def _on_role_changed(self, row: int, new_role: str) -> None:
        item = self.ch_table.item(row, 2)
        if item is None:
            return
        display = "UV" if new_role.lower() == "uv" else new_role.replace("_", " ").title()
        item.setText(display)

    def _remove_selected_channel(self) -> None:
        row = self.ch_table.currentRow()
        if row >= 0 and self.ch_table.rowCount() > 1:
            self.ch_table.removeRow(row)
            self._renumber_offsets()

    def _move_selected_channel(self, delta: int) -> None:
        row = self.ch_table.currentRow()
        if row < 0 and self.ch_table.selectedIndexes():
            row = self.ch_table.selectedIndexes()[0].row()
        target = row + delta
        if row < 0 or not (0 <= target < self.ch_table.rowCount()):
            return
        # Snapshot both rows
        def _snap(r: int) -> tuple[str, str, int]:
            rc = self.ch_table.cellWidget(r, 1)
            lbl = self.ch_table.item(r, 2)
            sp = self.ch_table.cellWidget(r, 3)
            return (
                rc.currentText() if isinstance(rc, QComboBox) else "raw",
                lbl.text() if lbl else "Channel",
                sp.value() if isinstance(sp, QSpinBox) else 0,
            )

        a = _snap(row)
        b = _snap(target)
        for r, vals in ((row, b), (target, a)):
            rc = self.ch_table.cellWidget(r, 1)
            if isinstance(rc, QComboBox):
                rc.setCurrentText(vals[0])
            lbl = self.ch_table.item(r, 2)
            if lbl:
                lbl.setText(vals[1])
            sp = self.ch_table.cellWidget(r, 3)
            if isinstance(sp, QSpinBox):
                sp.setValue(vals[2])
        self.ch_table.selectRow(target)

    def _renumber_offsets(self) -> None:
        for r in range(self.ch_table.rowCount()):
            item = self.ch_table.item(r, 0)
            if item:
                item.setText(f"Ch {r + 1}")

    def _on_accept(self) -> None:
        if not self.name_edit.text().strip():
            QMessageBox.warning(self, "Invalid Name", "Please enter a Fixture Name.")
            return
        if self.ch_table.rowCount() < 1:
            QMessageBox.warning(self, "No Channels", "Add at least one DMX channel.")
            return
        self.save_as_new = False
        self.accept()

    def _on_save_as_new(self) -> None:
        if not self.name_edit.text().strip():
            QMessageBox.warning(self, "Invalid Name", "Please enter a Fixture Name.")
            return
        if self.ch_table.rowCount() < 1:
            QMessageBox.warning(self, "No Channels", "Add at least one DMX channel.")
            return
        self.save_as_new = True
        self.accept()

    def build_profile(self) -> dict[str, Any]:
        """Build the serialized fixture personality dictionary."""
        name = _strip_channel_count(self.name_edit.text().strip()) or "Custom Fixture"
        pid = self.id_edit.text().strip() or _slugify(name)
        if self.save_as_new:
            base = _slugify(name) if (not pid or pid == self._original_id) else _slugify(pid)
            candidate = base
            if candidate == self._original_id or candidate in self._existing_ids:
                if f"{base}_custom" not in self._existing_ids and f"{base}_custom" != self._original_id:
                    candidate = f"{base}_custom"
                else:
                    n = 2
                    while f"{base}_{n}" in self._existing_ids or f"{base}_{n}" == self._original_id:
                        n += 1
                    candidate = f"{base}_{n}"
            pid = candidate
        channels: list[dict[str, Any]] = []
        for r in range(self.ch_table.rowCount()):
            rc = self.ch_table.cellWidget(r, 1)
            lbl = self.ch_table.item(r, 2)
            sp = self.ch_table.cellWidget(r, 3)
            role = rc.currentText() if isinstance(rc, QComboBox) else "raw"
            label = (lbl.text().strip() if lbl else "") or f"Ch {r + 1}"
            dval = sp.value() if isinstance(sp, QSpinBox) else 0
            channels.append({"offset": r, "role": role, "label": label, "default": dval})
        return {
            "id": pid,
            "name": name,
            "footprint": len(channels),
            "virtual_dimmer": False,
            "channels": channels,
        }


class HSVColorWheel(QWidget):
    """Interactive circular HSV color wheel decomposing hues into RGBWAUV values."""

    color_picked = Signal(float, float)  # hue_deg (0-360), sat (0-1)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setMinimumSize(130, 130)
        self.setMaximumSize(165, 165)
        self._hue = 0.0
        self._sat = 0.0

    def set_hs(self, hue_deg: float, sat: float) -> None:
        self._hue = hue_deg % 360.0
        self._sat = max(0.0, min(1.0, sat))
        self.update()

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        side = min(self.width(), self.height()) - 10
        radius = side / 2.0
        center = QPointF(self.width() / 2.0, self.height() / 2.0)

        conical = QConicalGradient(center, 0.0)
        for step in range(7):
            frac = step / 6.0
            conical.setColorAt(frac, QColor.fromHsvF(frac % 1.0, 1.0, 1.0))
        painter.setBrush(QBrush(conical))
        painter.setPen(QPen(QColor("#1F2A22"), 2))
        painter.drawEllipse(center, radius, radius)

        radial = QRadialGradient(center, radius)
        radial.setColorAt(0.0, QColor(255, 255, 255, 255))
        radial.setColorAt(1.0, QColor(255, 255, 255, 0))
        painter.setBrush(QBrush(radial))
        painter.setPen(Qt.NoPen)
        painter.drawEllipse(center, radius, radius)

        angle = math.radians(self._hue)
        px = center.x() + math.cos(angle) * self._sat * radius
        py = center.y() - math.sin(angle) * self._sat * radius
        painter.setBrush(Qt.NoBrush)
        painter.setPen(QPen(QColor("#000000"), 3))
        painter.drawEllipse(QPointF(px, py), 6, 6)
        painter.setPen(QPen(QColor("#FFFFFF"), 1.5))
        painter.drawEllipse(QPointF(px, py), 6, 6)

    def mousePressEvent(self, event) -> None:
        self._pick_at(event.position())

    def mouseMoveEvent(self, event) -> None:
        if event.buttons() & Qt.LeftButton:
            self._pick_at(event.position())

    def _pick_at(self, pos: QPointF) -> None:
        side = min(self.width(), self.height()) - 10
        radius = max(1.0, side / 2.0)
        cx, cy = self.width() / 2.0, self.height() / 2.0
        dx = pos.x() - cx
        dy = cy - pos.y()
        dist = math.hypot(dx, dy)
        sat = min(1.0, dist / radius)
        hue = (math.degrees(math.atan2(dy, dx)) + 360.0) % 360.0
        self.set_hs(hue, sat)
        self.color_picked.emit(hue, sat)


class StagePad2D(QWidget):
    """2D XY Stage Pad translating position into 16-bit Pan/Tilt DMX values."""

    position_changed = Signal(int, int)  # pan_16bit, tilt_16bit

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setMinimumSize(110, 100)
        self._pan = 32768
        self._tilt = 16384
        self._invert_h = False
        self._invert_v = False

    def set_invert(self, invert_h: bool, invert_v: bool) -> None:
        self._invert_h = bool(invert_h)
        self._invert_v = bool(invert_v)
        self.update()

    @property
    def pan_16bit(self) -> int:
        return self._pan

    @property
    def tilt_16bit(self) -> int:
        return self._tilt

    def set_pan_tilt(self, pan_16bit: int, tilt_16bit: int) -> None:
        self._pan = max(0, min(65535, int(pan_16bit)))
        self._tilt = max(0, min(65535, int(tilt_16bit)))
        self.update()

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        rect = self.rect().adjusted(4, 4, -4, -4)
        painter.fillRect(rect, QColor("#060907"))
        painter.setPen(QPen(QColor("#1F2A22"), 1))
        painter.drawRect(rect)

        cx = rect.center().x()
        cy = rect.center().y()
        painter.drawLine(rect.left(), cy, rect.right(), cy)
        painter.drawLine(cx, rect.top(), cx, rect.bottom())

        nx = self._pan / 65535.0
        ny = self._tilt / 65535.0
        if self._invert_h:
            nx = 1.0 - nx
        if self._invert_v:
            ny = 1.0 - ny
        px = rect.left() + nx * rect.width()
        py = rect.top() + ny * rect.height()
        painter.setPen(QPen(QColor("#50C878"), 2))
        painter.setBrush(QBrush(QColor("#1E5631")))
        painter.drawEllipse(QPointF(px, py), 7, 7)

    def mousePressEvent(self, event) -> None:
        self._update_from_pos(event.position())

    def mouseMoveEvent(self, event) -> None:
        if event.buttons() & Qt.LeftButton:
            self._update_from_pos(event.position())

    def _update_from_pos(self, pos: QPointF) -> None:
        rect = self.rect().adjusted(4, 4, -4, -4)
        nx = max(0.0, min(1.0, (pos.x() - rect.left()) / max(1.0, rect.width())))
        ny = max(0.0, min(1.0, (pos.y() - rect.top()) / max(1.0, rect.height())))
        if self._invert_h:
            nx = 1.0 - nx
        if self._invert_v:
            ny = 1.0 - ny
        pan = int(round(nx * 65535))
        tilt = int(round(ny * 65535))
        self.set_pan_tilt(pan, tilt)
        self.position_changed.emit(pan, tilt)


class _ClickableParamLabel(QLabel):
    """Clickable slider parameter label that extracts parameter metadata & current value."""

    clicked = Signal()

    def __init__(self, text: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._full_text = text
        self.setCursor(Qt.PointingHandCursor)

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton:
            self.clicked.emit()
            event.accept()
            return
        super().mousePressEvent(event)


class LightInspectorWidget(QWidget):
    """Tab 4: Instant patcher, Custom Fixture Editor, Groups panel, HSV, Extra DMX channels, Stage Pad."""

    show_modified = Signal()
    record_cue_requested = Signal(dict, int, str, str)  # fixture_states, fade_time_ms, fade_curve, custom_name
    update_cue_requested = Signal(object)  # LightCue
    record_chase_requested = Signal(list, int, int, str, str)  # steps, step_dur_ms, xfade_ms, curve, custom_name
    update_chase_requested = Signal(object)  # ChaseCue
    parameter_selected = Signal(str, str, int)  # param_key, display_label, current_value
    create_special_requested = Signal(dict, str, object)  # fixture_states, suggested_name, row_color
    add_to_special_requested = Signal(str, dict)  # special_id, fixture_states

    def __init__(self, artnet: ArtNetEngine, parent=None, joystick_engine: Any = None) -> None:
        super().__init__(parent)
        self._artnet = artnet
        self._joystick_engine = joystick_engine
        self._show: Show | None = None
        self._cue: LightCue | None = None
        self._chase_cue: ChaseCue | None = None
        self._chase_preset: ChasePreset | None = None
        self._chase_steps: list[dict[str, dict[str, Any]]] = []
        self._chase_dirty = False
        self._default_chase_id: str | None = None
        self._selected_channels: list[int] = []
        self._updating_ui = False
        self._locked = False
        self._cue_dirty = False
        self._extra_sliders: dict[int, tuple[QSlider, QLabel]] = {}  # offset -> (slider, value_label)

        root = QHBoxLayout(self)
        root.setContentsMargins(6, 6, 6, 6)
        root.setSpacing(8)

        # Left column: Spacious 2-tab Patcher & Groups + Quick-Assign & Checkable Membership
        left_tabs = QTabWidget()

        # Tab A: Fixture Patch & Quick Group Assignment
        patch_tab = QWidget()
        patch_layout = QVBoxLayout(patch_tab)
        patch_layout.setContentsMargins(6, 6, 6, 6)
        patch_layout.setSpacing(5)

        patch_row1 = QHBoxLayout()
        patch_row2 = QHBoxLayout()
        self._recent_profile_ids: list[str] = self._load_recent_profile_ids()
        self._profile_label_to_id: dict[str, str] = {}
        self.profile_combo = QComboBox()
        self.profile_combo.setEditable(True)
        self.profile_combo.setInsertPolicy(QComboBox.NoInsert)
        self.profile_combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.profile_combo.setMinimumContentsLength(14)
        self.profile_combo.lineEdit().setPlaceholderText("Search fixture profiles...")
        self._profile_completer_model = QStringListModel(self)
        self._profile_completer = QCompleter(self._profile_completer_model, self)
        self._profile_completer.setCaseSensitivity(Qt.CaseInsensitive)
        self._profile_completer.setFilterMode(Qt.MatchContains)
        self._profile_completer.setCompletionMode(QCompleter.PopupCompletion)
        self.profile_combo.setCompleter(self._profile_completer)
        self.edit_profile_btn = QPushButton("Edit")
        self.edit_profile_btn.setToolTip("Edit the selected fixture profile or save as a new custom profile")
        self.uni_spin = QSpinBox()
        self.uni_spin.setRange(0, 32767)
        self.uni_spin.setPrefix("U")
        self.uni_spin.setFixedWidth(88)
        self.addr_spin = QSpinBox()
        self.addr_spin.setRange(1, 512)
        self.addr_spin.setPrefix("DMX ")
        self.addr_spin.setFixedWidth(104)
        self.qty_spin = QSpinBox()
        self.qty_spin.setRange(1, 99)
        self.qty_spin.setValue(1)
        self.qty_spin.setPrefix("×")
        self.qty_spin.setFixedWidth(75)
        self.qty_spin.setToolTip("Number of fixtures to add at once (1–99)")
        self.label_edit = QLineEdit()
        self.label_edit.setPlaceholderText("Fixture Label")
        self.label_edit.setMaximumWidth(120)
        self.add_patch_btn = QPushButton("+ Add Fixture")
        self.add_patch_btn.setStyleSheet("padding: 3px 6px;")
        self.remove_patch_btn = QPushButton("- Remove")

        patch_row1.addWidget(self.profile_combo, 1)
        patch_row1.addWidget(self.edit_profile_btn)
        patch_row1.addWidget(self.remove_patch_btn)

        patch_row2.addWidget(self.uni_spin)
        patch_row2.addWidget(self.addr_spin)
        patch_row2.addWidget(self.qty_spin)
        patch_row2.addWidget(self.label_edit, 1)
        patch_row2.addWidget(self.add_patch_btn)
        patch_layout.addLayout(patch_row1)
        patch_layout.addLayout(patch_row2)

        # Proactive banner shown only when the current show has no patched fixtures
        self.import_show_bar = QWidget()
        self.import_show_bar.setStyleSheet(
            "background-color: #1f242c; border: 1px solid #3c4452; border-radius: 5px;"
        )
        imp_l = QHBoxLayout(self.import_show_bar)
        imp_l.setContentsMargins(8, 5, 8, 5)
        imp_l.setSpacing(6)
        imp_lbl = QLabel("Load patch from show:")
        imp_lbl.setStyleSheet("color: #c7d4ea; border: none; background: transparent; font-size: 11px;")
        self.import_show_combo = QComboBox()
        self.import_show_combo.setMinimumWidth(140)
        self.import_show_combo.setStyleSheet("border: 1px solid #454f5e; background: #14171c;")
        self.load_show_patch_btn = QPushButton("Load Patch")
        self.load_show_patch_btn.setStyleSheet(
            "QPushButton { background-color: #2f5fb8; color: #ffffff; border: 1px solid #4c7ee0; "
            "border-radius: 4px; padding: 3px 10px; font-weight: 600; }"
            "QPushButton:hover { background-color: #3b71d6; }"
            "QPushButton:disabled { background-color: #23272e; color: #6c7582; border-color: #323842; }"
        )
        self.load_show_patch_btn.clicked.connect(self._load_patch_from_selected_show)
        self.refresh_show_patch_btn = QPushButton("↻")
        self.refresh_show_patch_btn.setFixedWidth(26)
        self.refresh_show_patch_btn.setToolTip("Rescan shows with lighting patches")
        self.refresh_show_patch_btn.clicked.connect(self._refresh_available_show_patches)
        imp_l.addWidget(imp_lbl)
        imp_l.addWidget(self.import_show_combo, 1)
        imp_l.addWidget(self.load_show_patch_btn)
        imp_l.addWidget(self.refresh_show_patch_btn)
        patch_layout.addWidget(self.import_show_bar)

        self.patch_table = QTableWidget(0, 6)
        self.patch_table.setHorizontalHeaderLabels(["Ch", "Label", "Profile", "Univ", "DMX", "Groups"])
        self.patch_table.verticalHeader().setVisible(False)
        hdr = self.patch_table.horizontalHeader()
        hdr.setSectionResizeMode(QHeaderView.Stretch)
        for col, w_px in ((0, 40), (3, 64), (4, 48)):
            hdr.setSectionResizeMode(col, QHeaderView.Fixed)
            hdr.resizeSection(col, w_px)
        hdr.setSectionResizeMode(5, QHeaderView.Interactive)
        hdr.resizeSection(5, 91)
        self.patch_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.patch_table.setSelectionMode(QTableWidget.ExtendedSelection)
        self.patch_table.setMinimumWidth(220)
        self.patch_table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.patch_table.customContextMenuRequested.connect(self._on_patch_context_menu)
        patch_layout.addWidget(self.patch_table, 1)

        # Quick add/remove selected fixtures to/from any existing group right from Patch tab
        quick_grp_row = QHBoxLayout()
        self.quick_group_combo = QComboBox()
        self.quick_add_grp_btn = QPushButton("+ Add to Group")
        self.quick_rem_grp_btn = QPushButton("- Remove from Group")
        self.quick_new_grp_btn = QPushButton("New Group...")
        quick_grp_row.addWidget(QLabel("Group:"))
        quick_grp_row.addWidget(self.quick_group_combo, 1)
        quick_grp_row.addWidget(self.quick_add_grp_btn)
        quick_grp_row.addWidget(self.quick_rem_grp_btn)
        quick_grp_row.addWidget(self.quick_new_grp_btn)
        patch_layout.addLayout(quick_grp_row)

        patch_io_row = QHBoxLayout()
        self.export_plot_btn = QPushButton("Export Plot (CSV)...")
        self.export_backup_btn = QPushButton("Backup Patch (JSON)...")
        self.import_backup_btn = QPushButton("Import Backup...")
        patch_io_row.addWidget(self.export_plot_btn)
        patch_io_row.addWidget(self.export_backup_btn)
        patch_io_row.addWidget(self.import_backup_btn)
        patch_layout.addLayout(patch_io_row)

        gm_row = QHBoxLayout()
        self.locate_btn = QPushButton("Locate")
        self.locate_btn.setCheckable(True)
        self.gm_label = QLabel("Grand Master: 100%")
        self.gm_label.setFixedWidth(self.gm_label.fontMetrics().horizontalAdvance("Grand Master: 100%") + 8)
        self.gm_slider = QSlider(Qt.Horizontal)
        self.gm_slider.setRange(0, 100)
        self.gm_slider.setValue(100)
        enable_right_click_reset(self.gm_slider, 100)
        gm_row.addWidget(self.locate_btn)
        gm_row.addWidget(self.gm_label)
        gm_row.addWidget(self.gm_slider, 1)
        patch_layout.addLayout(gm_row)
        # Tab A (Left, Default): Fixture Groups (Groups list + Assigned Members + 1-click Checkable Membership)
        grp_tab = QWidget()
        grp_main = QHBoxLayout(grp_tab)
        grp_main.setContentsMargins(6, 6, 6, 6)

        grp_left = QVBoxLayout()
        self.groups_list = QListWidget()
        self.groups_list.setMinimumWidth(70)
        self.groups_list.setMaximumWidth(115)
        self.groups_list.setEditTriggers(QAbstractItemView.DoubleClicked | QAbstractItemView.EditKeyPressed)
        self.groups_list.setContextMenuPolicy(Qt.CustomContextMenu)
        self.groups_list.customContextMenuRequested.connect(self._on_groups_context_menu)
        grp_btns = QHBoxLayout()
        grp_btns.setSpacing(2)
        self.new_group_btn = QPushButton("+")
        self.new_group_btn.setToolTip("Create new group")
        self.rename_group_btn = QPushButton("Ren")
        self.rename_group_btn.setToolTip("Rename selected group")
        self.del_group_btn = QPushButton("Del")
        self.del_group_btn.setToolTip("Delete selected group")
        for b in (self.new_group_btn, self.rename_group_btn, self.del_group_btn):
            b.setMaximumWidth(36)
            b.setStyleSheet("padding: 2px 4px;")
            grp_btns.addWidget(b)
        grp_left.addWidget(QLabel("Groups:"))
        grp_left.addWidget(self.groups_list, 1)
        grp_left.addLayout(grp_btns)

        grp_check_col = QVBoxLayout()
        self.group_membership_label = QLabel("Membership:")
        grp_check_col.addWidget(self.group_membership_label)
        self.group_checklist = QListWidget()
        self.group_checklist.setMinimumWidth(140)
        self.group_checklist.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.group_checklist.setContextMenuPolicy(Qt.CustomContextMenu)
        self.group_checklist.customContextMenuRequested.connect(self._on_group_checklist_context_menu)
        self.group_checklist.setToolTip(
            "Check/uncheck to edit group membership; click a row to select & adjust that fixture individually"
        )
        grp_check_col.addWidget(self.group_checklist, 1)

        grp_main.addLayout(grp_left, 0)
        grp_main.addLayout(grp_check_col, 1)
        self.left_tabs = left_tabs
        left_tabs.addTab(grp_tab, "Fixture Groups")
        left_tabs.addTab(patch_tab, "Patch Fixtures")

        # Tab C: Chase Effects Builder (up to 100 steps)
        chase_tab = QWidget()
        chase_main = QHBoxLayout(chase_tab)
        chase_main.setContentsMargins(6, 6, 6, 6)
        chase_left = QVBoxLayout()
        self.chase_steps_list = QListWidget()
        self.chase_steps_list.setMinimumWidth(65)
        self.chase_steps_list.setMaximumWidth(135)
        chase_step_btns = QHBoxLayout()
        chase_step_btns.setSpacing(2)
        self.chase_add_step_btn = QPushButton("+")
        self.chase_add_step_btn.setToolTip("Capture current active/edited lighting look as a chase step (max 100)")
        self.chase_rem_step_btn = QPushButton("-")
        self.chase_rem_step_btn.setToolTip("Remove selected step")
        for cb in (self.chase_add_step_btn, self.chase_rem_step_btn):
            cb.setMaximumWidth(40)
            cb.setStyleSheet("padding: 2px 4px;")
            chase_step_btns.addWidget(cb)
        chase_left.addWidget(QLabel("Chase Steps:"))
        chase_left.addWidget(self.chase_steps_list, 1)
        chase_left.addLayout(chase_step_btns)

        chase_ch_col = QVBoxLayout()
        chase_ch_col.addWidget(QLabel("Step Channels:"))
        self.chase_step_channels_list = QListWidget()
        self.chase_step_channels_list.setMinimumWidth(80)
        self.chase_step_channels_list.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.chase_step_channels_list.setToolTip("Select individual channels in this step to inspect or edit")
        chase_ch_col.addWidget(self.chase_step_channels_list, 1)

        chase_right = QVBoxLayout()
        target_row = QHBoxLayout()
        target_row.addWidget(QLabel("Target:"))
        self.chase_target_combo = QComboBox()
        self.chase_target_combo.setToolTip("Target chase for '+ Chase Step' (auto-selects single or top chase)")
        self.chase_default_btn = make_toggle_button("Default")
        self.chase_default_btn.setToolTip("Pin the selected chase as default target for '+ Chase Step'")
        target_row.addWidget(self.chase_target_combo, 1)
        target_row.addWidget(self.chase_default_btn)
        chase_right.addLayout(target_row)

        chase_lib_row = QHBoxLayout()
        self.new_chase_btn = QPushButton("+ New")
        self.new_chase_btn.setToolTip("Add a new chase to the library without deleting existing chases")
        self.del_chase_btn = QPushButton("- Del")
        self.del_chase_btn.setToolTip("Delete the selected library chase preset")
        chase_lib_row.addWidget(self.new_chase_btn)
        chase_lib_row.addWidget(self.del_chase_btn)
        chase_right.addLayout(chase_lib_row)

        chase_form = QFormLayout()
        self.chase_step_dur_spin = QSpinBox()
        self.chase_step_dur_spin.setRange(0, 60000)
        self.chase_step_dur_spin.setSingleStep(100)
        self.chase_step_dur_spin.setValue(1000)
        self.chase_step_dur_spin.setSuffix(" ms")
        self.chase_xfade_spin = QSpinBox()
        self.chase_xfade_spin.setRange(0, 30000)
        self.chase_xfade_spin.setSingleStep(50)
        self.chase_xfade_spin.setValue(250)
        self.chase_xfade_spin.setSuffix(" ms")
        self.chase_xfade_spin.setToolTip("Crossfade time between steps (0 ms = instant snap)")
        chase_form.addRow("Step Dur:", self.chase_step_dur_spin)
        chase_form.addRow("Crossfade:", self.chase_xfade_spin)
        chase_right.addLayout(chase_form)

        self.chase_name_edit = QLineEdit()
        self.chase_name_edit.setPlaceholderText("Optional chase name...")
        chase_right.addWidget(self.chase_name_edit)

        self.record_chase_btn = QPushButton("● Record Chase")
        self.record_chase_btn.setStyleSheet(
            "QPushButton { background-color: #B91C1C; color: #FFFFFF; border: 1px solid #FF3B30; "
            "border-radius: 4px; padding: 6px 10px; font-weight: 700; }"
            "QPushButton:hover { background-color: #DC2626; }"
        )
        self.update_chase_btn = QPushButton("Update Chase")
        self.update_chase_btn.setEnabled(False)
        self.update_chase_btn.setStyleSheet(
            "QPushButton:enabled { background-color: #1E5631; color: #E6ECE8; border: 1px solid #50C878; font-weight: 700; }"
            "QPushButton:disabled { color: #55635A; }"
        )
        chase_right.addWidget(self.record_chase_btn)
        chase_right.addWidget(self.update_chase_btn)
        chase_preview_row = QHBoxLayout()
        self.preview_chase_btn = QPushButton("▶ Preview Chase")
        self.preview_chase_btn.setToolTip("Preview this chase live on Art-Net without recording a cue")
        self.stop_chase_btn = QPushButton("■ Stop Chase")
        self.stop_chase_btn.setToolTip("Stop the live chase preview")
        chase_preview_row.addWidget(self.preview_chase_btn)
        chase_preview_row.addWidget(self.stop_chase_btn)
        chase_right.addLayout(chase_preview_row)
        chase_step_edit_row = QHBoxLayout()
        self.chase_upd_step_btn = QPushButton("Update Step")
        self.chase_upd_step_btn.setToolTip("Overwrite selected step with current lighting look")
        self.chase_clear_steps_btn = QPushButton("Clear All Steps")
        self.chase_clear_steps_btn.setToolTip("Clear all steps")
        chase_step_edit_row.addWidget(self.chase_upd_step_btn)
        chase_step_edit_row.addWidget(self.chase_clear_steps_btn)
        chase_right.addLayout(chase_step_edit_row)
        chase_right.addStretch(1)

        chase_main.addLayout(chase_left, 1)
        chase_main.addLayout(chase_ch_col, 2)
        chase_main.addLayout(chase_right, 2)
        left_tabs.addTab(chase_tab, "Chases")
        self.joystick_panel = None
        if self._joystick_engine is not None:
            from ui.joystick_panel import JoystickPanelWidget

            self._joystick_engine.set_callbacks(on_parameter_lookup=self.read_current_param_value)
            self.joystick_panel = JoystickPanelWidget(
                self._joystick_engine, self, param_provider=self.available_dmx_parameters
            )
            self.joystick_panel.modified.connect(self.show_modified)
            self.parameter_selected.connect(self.joystick_panel.capture_parameter)
            left_tabs.addTab(self.joystick_panel, "Joystick")
        self._left_tabs = left_tabs
        left_tabs.setCurrentIndex(0)

        root.addWidget(left_tabs, 2)

        # Middle column: Dimmer + HSV Wheel + RGBWAUV + Dynamic Extra/Effect Channels (Strobe, Sound Mode, etc.)
        mid_box = QGroupBox("Dimmer, Color & Effects")
        mid_layout = QHBoxLayout(mid_box)

        wheel_col = QVBoxLayout()
        self.hsv_wheel = HSVColorWheel()
        self.hsv_wheel.setMinimumSize(105, 105)
        self.hsv_wheel.setMaximumSize(130, 130)
        wheel_col.addWidget(self.hsv_wheel, alignment=Qt.AlignCenter)

        # Favorite Colors under the wheel (7 columns x 3 rows = 21 slots; click empty slot to save)
        fav_col = QVBoxLayout()
        fav_col.setSpacing(4)
        fav_grid = QGridLayout()
        fav_grid.setSpacing(3)
        self._fav_buttons: list[QPushButton] = []
        for idx in range(21):
            fb = QPushButton()
            fb.setFixedSize(22, 22)
            fb.setContextMenuPolicy(Qt.CustomContextMenu)
            fb.clicked.connect(lambda _c=False, i=idx: self._apply_favorite_color(i))
            fb.customContextMenuRequested.connect(lambda pos, i=idx, b=fb: self._fav_context_menu(i, b.mapToGlobal(pos)))
            self._fav_buttons.append(fb)
            fav_grid.addWidget(fb, idx // 7, idx % 7)
        fav_col.addLayout(fav_grid)
        wheel_col.addLayout(fav_col)

        fade_form = QFormLayout()
        self.curve_combo = QComboBox()
        self.curve_combo.addItems(["linear", "s_curve"])
        fade_form.addRow("Curve:", self.curve_combo)
        wheel_col.addLayout(fade_form)

        self.record_name_edit = QLineEdit()
        self.record_name_edit.setPlaceholderText("Optional cue name...")
        self.record_name_edit.setToolTip("Optional name for the newly recorded Light Cue (leave blank for auto-name)")
        wheel_col.addWidget(self.record_name_edit)

        self.record_cue_btn = QPushButton("● Record Cue")
        self.record_cue_btn.setToolTip("Save current active/edited lighting values as a new Light Cue")
        self.record_cue_btn.setStyleSheet(
            "QPushButton { background-color: #B91C1C; color: #FFFFFF; border: 1px solid #FF3B30; "
            "border-radius: 4px; padding: 6px 10px; font-weight: 700; }"
            "QPushButton:hover { background-color: #DC2626; border-color: #FF6961; }"
            "QPushButton:pressed { background-color: #991B1B; }"
        )
        self.match_color_btn = QPushButton("Match\nColor")
        self.match_color_btn.setCheckable(True)
        self.match_color_btn.setChecked(True)
        self.match_color_btn.setFixedWidth(54)
        self.match_color_btn.setToolTip(
            "When enabled, newly recorded Light Cues inherit the currently shown color wheel color as their cue row color"
        )
        self.last_recorded_row_color: str | None = None
        self.match_color_btn.toggled.connect(lambda _c: self._update_match_color_button())
        self._update_match_color_button()

        self.update_cue_btn = QPushButton("Update Cue")
        self.update_cue_btn.setEnabled(False)
        self.update_cue_btn.setToolTip("Commit modified parameters to the currently selected Light Cue")
        self.update_cue_btn.setStyleSheet(
            "QPushButton:enabled { background-color: #1E5631; color: #E6ECE8; border: 1px solid #50C878; font-weight: 700; }"
            "QPushButton:disabled { color: #55635A; }"
        )
        rec_row = QHBoxLayout()
        rec_row.setSpacing(4)
        rec_row.addWidget(self.update_cue_btn, 1)
        self.add_chase_step_btn = QPushButton("+ Chase Step")
        self.add_chase_step_btn.setToolTip("Add current active look as a step to the targeted Chase")
        rec_row.addWidget(self.add_chase_step_btn)
        wheel_col.addLayout(rec_row)

        rec_action_row = QHBoxLayout()
        rec_action_row.setSpacing(4)
        rec_action_row.addWidget(self.record_cue_btn, 1)
        rec_action_row.addWidget(self.match_color_btn)
        wheel_col.addLayout(rec_action_row)
        mid_layout.addLayout(wheel_col)

        sliders_scroll = QScrollArea()
        sliders_scroll.setWidgetResizable(True)
        sliders_scroll.setFrameShape(QScrollArea.NoFrame)
        sliders_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        sliders_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        sliders_inner = QWidget()
        sliders_col = QVBoxLayout(sliders_inner)
        sliders_col.setContentsMargins(0, 0, 4, 0)
        sliders_col.setSpacing(2)
        core_form = QFormLayout()
        core_form.setVerticalSpacing(2)
        core_form.setHorizontalSpacing(6)
        self._slider_inputs: list[tuple[QLineEdit, QSlider]] = []
        self._core_slider_rows: dict[str, tuple[QLabel, QWidget]] = {}
        self._dimmer_slider = self._make_dmx_slider()
        self._dimmer_slider.setMinimumWidth(40)
        self._rgbwauv_sliders: list[QSlider] = []
        dim_lbl = self._make_ellipsized_slider_label(
            "Dimmer", on_click=lambda: self._on_param_label_clicked("dimmer", "Dimmer", self._dimmer_slider)
        )
        dim_row = self._make_channel_slider_row(self._dimmer_slider)
        self._core_slider_rows["dimmer"] = (dim_lbl, dim_row)
        core_form.addRow(dim_lbl, dim_row)
        for label in ("Red", "Green", "Blue", "White", "Amber", "UV"):
            s = self._make_dmx_slider()
            s.setMinimumWidth(40)
            self._rgbwauv_sliders.append(s)
            key = f"color:{label.lower()}"
            lbl = self._make_ellipsized_slider_label(
                label, on_click=lambda k=key, nm=label, sl=s: self._on_param_label_clicked(k, nm, sl)
            )
            rw = self._make_channel_slider_row(s)
            self._core_slider_rows[label.lower()] = (lbl, rw)
            core_form.addRow(lbl, rw)
        sliders_col.addLayout(core_form)

        # Dynamic Extra Channels (Strobe, Sound Mode, Auto Mode, Gobo, Raw, etc.)
        self.extra_container = QWidget()
        self.extra_form = QFormLayout(self.extra_container)
        self.extra_form.setContentsMargins(0, 0, 0, 0)
        self.extra_form.setVerticalSpacing(2)
        self.extra_form.setHorizontalSpacing(6)
        sliders_col.addWidget(self.extra_container)
        sliders_col.addStretch(1)
        sliders_scroll.setWidget(sliders_inner)

        mid_layout.addWidget(sliders_scroll, 1)
        root.addWidget(mid_box, 5)

        # Right column: 2D Stage Pad Mover & Zone Presets
        right_box = QGroupBox("2D Stage Pad (16-bit Pan/Tilt)")
        right_layout = QVBoxLayout(right_box)
        self.stage_pad = StagePad2D()
        right_layout.addWidget(self.stage_pad, 1)
        pt_row = QHBoxLayout()
        pt_row.setSpacing(4)
        pt_row.addWidget(QLabel("Pan:"))
        self.pan_spin = QSpinBox()
        self.pan_spin.setRange(0, 65535)
        self.pan_spin.setSingleStep(50)
        self.pan_spin.setButtonSymbols(QSpinBox.NoButtons)
        self.pan_spin.setValue(32768)
        self.pan_spin.setFixedWidth(56)
        self.pan_spin.setAlignment(Qt.AlignCenter)
        self.pan_spin.setToolTip("16-bit Pan (0–65535)")
        pt_row.addWidget(self.pan_spin)
        pt_row.addSpacing(4)
        pt_row.addWidget(QLabel("Tilt:"))
        self.tilt_spin = QSpinBox()
        self.tilt_spin.setRange(0, 65535)
        self.tilt_spin.setSingleStep(50)
        self.tilt_spin.setButtonSymbols(QSpinBox.NoButtons)
        self.tilt_spin.setValue(16384)
        self.tilt_spin.setFixedWidth(56)
        self.tilt_spin.setAlignment(Qt.AlignCenter)
        self.tilt_spin.setToolTip("16-bit Tilt (0–65535)")
        pt_row.addWidget(self.tilt_spin)
        pt_row.addSpacing(4)
        self.home_pt_btn = QPushButton("Home")
        self.home_pt_btn.setFixedWidth(56)
        self.home_pt_btn.setStyleSheet("padding: 2px 6px;")
        self.home_pt_btn.setToolTip(
            "Save current Pan/Tilt as Home (recalled on bootup).\n"
            "Right-click to go to Home or reset to default."
        )
        self.home_pt_btn.setContextMenuPolicy(Qt.CustomContextMenu)
        pt_row.addWidget(self.home_pt_btn)
        self.reset_pt_btn = QPushButton("Reset")
        self.reset_pt_btn.setFixedWidth(48)
        self.reset_pt_btn.setStyleSheet("padding: 2px 6px;")
        self.reset_pt_btn.setToolTip("Move selected fixture(s) to the saved Home Pan/Tilt position")
        pt_row.addWidget(self.reset_pt_btn)
        pt_row.addStretch(1)
        right_layout.addLayout(pt_row)
        inv_row = QHBoxLayout()
        inv_row.setSpacing(4)
        self.invert_h_chk = make_toggle_button("Invert H (Pan)")
        self.invert_h_chk.setStyleSheet("padding: 2px 6px;")
        self.invert_h_chk.setToolTip("Invert horizontal pad direction for Pan")
        self.invert_v_chk = make_toggle_button("Invert V (Tilt)")
        self.invert_v_chk.setStyleSheet("padding: 2px 6px;")
        self.invert_v_chk.setToolTip("Invert vertical pad direction for Tilt")
        self.joy_arm_btn = make_toggle_button("Joystick")
        self.joy_arm_btn.setStyleSheet("padding: 2px 6px;")
        self.joy_arm_btn.setToolTip(
            "Arm Followspot Joystick when this Light Cue triggers (Off = cue controls light; On = Joystick controls light)"
        )
        inv_row.addWidget(self.invert_h_chk)
        inv_row.addWidget(self.invert_v_chk)
        inv_row.addWidget(self.joy_arm_btn)
        inv_row.addStretch(1)
        right_layout.addLayout(inv_row)
        zone_scroll = QScrollArea()
        zone_scroll.setWidgetResizable(True)
        zone_scroll.setFrameShape(QScrollArea.NoFrame)
        zone_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        zone_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        zone_scroll.setMinimumHeight(34)
        zone_scroll.setMaximumHeight(78)
        self._zone_container = QWidget()
        self.zone_row = QGridLayout(self._zone_container)
        self.zone_row.setContentsMargins(0, 0, 2, 0)
        self.zone_row.setSpacing(3)
        self.zone_row.setAlignment(Qt.AlignTop | Qt.AlignLeft)
        zone_scroll.setWidget(self._zone_container)
        right_layout.addWidget(zone_scroll)
        zone_crud_row = QHBoxLayout()
        zone_crud_row.setSpacing(4)
        self.add_zone_btn = QPushButton("+ Preset")
        self.add_zone_btn.setToolTip("Save current Pan/Tilt as a new moving head preset")
        self.update_zone_btn = QPushButton("Update")
        self.update_zone_btn.setToolTip("Update selected preset with current Pan/Tilt")
        self.rename_zone_btn = QPushButton("Rename")
        self.rename_zone_btn.setToolTip("Rename selected moving head preset")
        self.remove_zone_btn = QPushButton("Remove")
        self.remove_zone_btn.setToolTip("Remove selected moving head preset")
        for zb in (self.add_zone_btn, self.update_zone_btn, self.rename_zone_btn, self.remove_zone_btn):
            zb.setStyleSheet("padding: 2px 6px;")
            zone_crud_row.addWidget(zb)
        right_layout.addLayout(zone_crud_row)
        self._active_zone_id: str | None = None
        root.addWidget(right_box, 2)

        # Wire signals
        self.edit_profile_btn.clicked.connect(self._edit_current_profile)
        self.profile_combo.activated.connect(self._on_profile_activated)
        self._profile_completer.activated.connect(self._on_profile_completer_activated)
        self.profile_combo.currentIndexChanged.connect(lambda _i: self._compute_next_free_address())
        self.uni_spin.valueChanged.connect(lambda _v: self._compute_next_free_address())
        self.add_patch_btn.clicked.connect(self._add_patched_fixture)
        self.remove_patch_btn.clicked.connect(self._remove_selected_fixtures)
        self.patch_table.itemSelectionChanged.connect(self._on_patch_selection_changed)
        self.patch_table.itemChanged.connect(self._on_patch_item_changed)
        self.patch_table.cellDoubleClicked.connect(self._on_patch_cell_double_clicked)

        self.groups_list.currentRowChanged.connect(lambda _r: self._refresh_group_members())
        self.groups_list.itemClicked.connect(lambda _it: self._select_group_fixtures())
        self.groups_list.itemChanged.connect(self._on_group_item_changed)
        self.add_zone_btn.clicked.connect(self._add_zone_preset)
        self.update_zone_btn.clicked.connect(self._update_zone_preset)
        self.rename_zone_btn.clicked.connect(self._rename_zone_preset)
        self.remove_zone_btn.clicked.connect(self._remove_zone_preset)
        self.export_plot_btn.clicked.connect(self._on_export_plot_csv)
        self.export_backup_btn.clicked.connect(self._on_export_backup_json)
        self.import_backup_btn.clicked.connect(self._on_import_backup_json)
        self.new_group_btn.clicked.connect(self._create_group)
        self.rename_group_btn.clicked.connect(self._rename_group)
        self.del_group_btn.clicked.connect(self._delete_group)
        self.quick_add_grp_btn.clicked.connect(self._quick_add_selected_to_group)
        self.chase_add_step_btn.clicked.connect(self._chase_add_step)
        self.chase_upd_step_btn.clicked.connect(self._chase_update_step)
        self.chase_rem_step_btn.clicked.connect(self._chase_remove_step)
        self.chase_clear_steps_btn.clicked.connect(self._chase_clear_steps)
        self.chase_steps_list.currentRowChanged.connect(self._chase_preview_step)
        self.chase_steps_list.itemClicked.connect(lambda _it: self._chase_preview_step(self.chase_steps_list.currentRow()))
        self.chase_step_channels_list.itemSelectionChanged.connect(self._on_chase_step_channel_selected)
        self.chase_step_dur_spin.valueChanged.connect(self._mark_chase_dirty)
        self.chase_xfade_spin.valueChanged.connect(self._mark_chase_dirty)
        self.record_chase_btn.clicked.connect(self._on_record_chase_clicked)
        self.update_chase_btn.clicked.connect(self._on_update_chase_clicked)
        self.chase_target_combo.currentIndexChanged.connect(self._on_chase_target_changed)
        self.chase_default_btn.toggled.connect(self._on_chase_default_toggled)
        self.new_chase_btn.clicked.connect(self._on_new_chase_clicked)
        self.del_chase_btn.clicked.connect(self._on_delete_chase_clicked)
        self.chase_name_edit.editingFinished.connect(self._on_chase_name_edited)
        self.preview_chase_btn.clicked.connect(self._preview_chase_clicked)
        self.stop_chase_btn.clicked.connect(self._stop_chase_clicked)
        self.add_chase_step_btn.clicked.connect(self._on_quick_add_chase_step)
        self.quick_rem_grp_btn.clicked.connect(self._quick_remove_selected_from_group)
        self.quick_new_grp_btn.clicked.connect(self._create_group)
        self.group_checklist.itemChanged.connect(self._on_group_checklist_changed)
        self.group_checklist.itemSelectionChanged.connect(self._on_group_checklist_selection_changed)

        self.locate_btn.toggled.connect(self._on_locate_toggled)
        self.gm_slider.valueChanged.connect(self._on_grand_master_changed)
        self.curve_combo.currentTextChanged.connect(self._on_fade_changed)
        self.hsv_wheel.color_picked.connect(self._on_hsv_picked)
        self._dimmer_slider.valueChanged.connect(self._on_slider_edited)
        for s in self._rgbwauv_sliders:
            s.valueChanged.connect(self._on_slider_edited)
        self.stage_pad.position_changed.connect(self._on_stage_pad_moved)
        self.pan_spin.valueChanged.connect(lambda _v: self._on_pan_tilt_spin_changed())
        self.tilt_spin.valueChanged.connect(lambda _v: self._on_pan_tilt_spin_changed())
        self.home_pt_btn.clicked.connect(self._save_home_pan_tilt)
        self.home_pt_btn.customContextMenuRequested.connect(self._home_pt_context_menu)
        self.reset_pt_btn.clicked.connect(self._go_to_home_pan_tilt)
        self.invert_h_chk.toggled.connect(self._on_pad_invert_toggled)
        self.invert_v_chk.toggled.connect(self._on_pad_invert_toggled)
        self.joy_arm_btn.toggled.connect(self._on_pad_joystick_toggled)
        self._load_home_pan_tilt()
        self.record_cue_btn.clicked.connect(self._on_record_cue_clicked)
        self.update_cue_btn.clicked.connect(self._on_update_cue_clicked)
        self.label_edit.returnPressed.connect(self._add_patched_fixture)
        # [M7] Do not auto-patch on blur; only add on label Return or clicking + Add Fixture
        self.addr_spin.editingFinished.connect(lambda: None)

        self._refresh_profile_combo()
        self._chase_feedback_timer = QTimer(self)
        self._chase_feedback_timer.setTimerType(Qt.PreciseTimer)
        self._chase_feedback_timer.setInterval(25)
        self._chase_feedback_timer.timeout.connect(self._poll_chase_slider_feedback)
        self._chase_feedback_timer.start()

    def _make_channel_slider_row(self, slider: QSlider) -> QWidget:
        slider.setFixedHeight(18)
        edit = QLineEdit(str(slider.value()))
        edit.setFixedSize(40, 20)
        edit.setAlignment(Qt.AlignRight)
        edit.setStyleSheet("padding: 0px 3px; font-size: 11px;")
        edit.setToolTip("Enter 0–255 or 0%–100% (press Enter)")
        slider.valueChanged.connect(
            lambda val, ed=edit: (ed.blockSignals(True), ed.setText(str(val)), ed.blockSignals(False))
        )

        def _commit() -> None:
            txt = edit.text().strip()
            if not txt:
                edit.setText(str(slider.value()))
                return
            try:
                if txt.endswith("%"):
                    pct = max(0.0, min(100.0, float(txt[:-1].strip())))
                    val = int(round((pct / 100.0) * 255.0))
                else:
                    val = max(0, min(255, int(round(float(txt)))))
                slider.setValue(val)
                edit.setText(str(val))
            except ValueError:
                edit.setText(str(slider.value()))

        edit.editingFinished.connect(_commit)
        self._slider_inputs.append((edit, slider))
        w = QWidget()
        l = QHBoxLayout(w)
        l.setContentsMargins(0, 0, 0, 0)
        l.setSpacing(4)
        l.addWidget(slider, 1)
        l.addWidget(edit)
        return w

    def _refresh_favorite_colors(self) -> None:
        favs = list(getattr(self._show.settings, "favorite_colors", []) or []) if self._show else []
        for idx, btn in enumerate(self._fav_buttons):
            if idx < len(favs) and len(favs[idx]) >= 3:
                r, g, b = int(favs[idx][0]), int(favs[idx][1]), int(favs[idx][2])
                btn.setStyleSheet(
                    f"background-color: rgb({r},{g},{b}); border: 1px solid #50C878; border-radius: 3px;"
                )
                btn.setToolTip(f"RGB({r}, {g}, {b}) — click to apply, right-click to clear")
                btn.setEnabled(True)
            else:
                btn.setStyleSheet("background-color: #0D110E; border: 1px dashed #2A382F; border-radius: 3px;")
                btn.setToolTip("Empty slot — click to save current color")
                btn.setEnabled(True)

    def _add_favorite_color(self) -> None:
        if self._show is None or self._locked:
            return
        r = self._rgbwauv_sliders[0].value()
        g = self._rgbwauv_sliders[1].value()
        b = self._rgbwauv_sliders[2].value()
        favs = list(getattr(self._show.settings, "favorite_colors", []) or [])
        if [r, g, b] not in favs:
            if len(favs) >= 18:
                favs.pop(0)
            favs.append([r, g, b])
            self._show.settings.favorite_colors = favs
            self._refresh_favorite_colors()
            self.show_modified.emit()

    def _apply_favorite_color(self, idx: int) -> None:
        if self._show is None:
            return
        favs = list(getattr(self._show.settings, "favorite_colors", []) or [])
        is_empty = not (0 <= idx < len(favs)) or not isinstance(favs[idx], list) or len(favs[idx]) < 3
        if is_empty:
            if self._locked:
                return
            r = self._rgbwauv_sliders[0].value()
            g = self._rgbwauv_sliders[1].value()
            b = self._rgbwauv_sliders[2].value()
            while len(favs) <= idx:
                favs.append([])
            favs[idx] = [r, g, b]
            self._show.settings.favorite_colors = favs[:21]
            self._refresh_favorite_colors()
            self.show_modified.emit()
            return
        r, g, b = int(favs[idx][0]), int(favs[idx][1]), int(favs[idx][2])
        self._updating_ui = True
        try:
            self._rgbwauv_sliders[0].setValue(max(0, min(255, r)))
            self._rgbwauv_sliders[1].setValue(max(0, min(255, g)))
            self._rgbwauv_sliders[2].setValue(max(0, min(255, b)))
        finally:
            self._updating_ui = False
        self._commit_controls_to_cue_and_live()

    def _fav_context_menu(self, idx: int, global_pos) -> None:
        if self._show is None or self._locked:
            return
        favs = list(getattr(self._show.settings, "favorite_colors", []) or [])
        if not (0 <= idx < len(favs)):
            return
        menu = QMenu(self)
        act_joy = None
        fav_rgb: tuple[int, int, int] | None = None
        if isinstance(favs[idx], list) and len(favs[idx]) >= 3 and self.joystick_panel is not None:
            fav_rgb = (int(favs[idx][0]), int(favs[idx][1]), int(favs[idx][2]))
            act_joy = menu.addAction("Add to Joystick Mapping")
            menu.addSeparator()
        act_clear = menu.addAction("Clear")
        act_clear_all = menu.addAction("Clear All")
        chosen = menu.exec(global_pos)
        if act_joy is not None and chosen == act_joy and fav_rgb is not None:
            if hasattr(self, "_left_tabs"):
                self._left_tabs.setCurrentWidget(self.joystick_panel)
            self.joystick_panel.capture_color_preset(*fav_rgb)
        elif chosen == act_clear:
            favs[idx] = []
            self._show.settings.favorite_colors = favs
            self._refresh_favorite_colors()
            self.show_modified.emit()
        elif chosen == act_clear_all:
            self._show.settings.favorite_colors = []
            self._refresh_favorite_colors()
            self.show_modified.emit()

    def _make_dmx_slider(self, default_value: int = 0) -> QSlider:
        s = QSlider(Qt.Horizontal)
        s.setRange(0, 255)
        return enable_right_click_reset(s, default_value)

    @staticmethod
    def _load_recent_profile_ids() -> list[str]:
        raw = QSettings("QCue", "ShowCue").value("recent_fixture_profiles", []) or []
        if isinstance(raw, str):
            raw = [raw]
        out: list[str] = []
        for item in raw:
            pid = str(item).strip()
            if pid and pid not in out:
                out.append(pid)
        return out[:8]

    def _record_recent_profile(self, pid: str | None) -> None:
        if not pid or pid not in self._artnet.profiles:
            return
        self._recent_profile_ids = [pid] + [p for p in self._recent_profile_ids if p != pid]
        self._recent_profile_ids = self._recent_profile_ids[:8]
        QSettings("QCue", "ShowCue").setValue("recent_fixture_profiles", self._recent_profile_ids)

    def _current_profile_id(self) -> str | None:
        pid = self.profile_combo.currentData()
        if isinstance(pid, str) and pid in self._artnet.profiles:
            return pid
        text = self.profile_combo.currentText().strip()
        mapped = self._profile_label_to_id.get(text)
        if mapped and mapped in self._artnet.profiles:
            return mapped
        return None

    def _on_profile_activated(self, index: int) -> None:
        pid = self.profile_combo.itemData(index)
        if isinstance(pid, str) and pid in self._artnet.profiles:
            self._record_recent_profile(pid)
            QTimer.singleShot(0, lambda p=pid: self._refresh_profile_combo(select_id=p))

    def _on_profile_completer_activated(self, text: str) -> None:
        pid = self._profile_label_to_id.get(text.strip())
        if pid and pid in self._artnet.profiles:
            self._record_recent_profile(pid)
            QTimer.singleShot(0, lambda p=pid: self._refresh_profile_combo(select_id=p))

    def _refresh_profile_combo(self, select_id: str | None = None) -> None:
        prev = select_id or self._current_profile_id()
        self.profile_combo.blockSignals(True)
        try:
            self.profile_combo.clear()
            self._profile_label_to_id.clear()
            model = self.profile_combo.model()
            all_profiles = self._artnet.profiles
            completer_labels: list[str] = []

            def _label_for(pid: str, pdata: dict[str, Any]) -> str:
                return _format_profile_label(pid, pdata)

            def _add_header(text: str) -> None:
                self.profile_combo.addItem(text, None)
                item = model.item(self.profile_combo.count() - 1) if hasattr(model, "item") else None
                if item is not None:
                    item.setEnabled(False)
                    item.setSelectable(False)
                    item.setForeground(QColor("#8b95a5"))

            recent = [pid for pid in self._recent_profile_ids if pid in all_profiles]
            recent_set = set(recent)

            if recent:
                _add_header("── Recently Used ──")
                for pid in recent:
                    lbl = _label_for(pid, all_profiles[pid])
                    self.profile_combo.addItem(lbl, pid)
                    self._profile_label_to_id[lbl] = pid
                    completer_labels.append(lbl)
                _add_header("── All Profiles ──")

            for pid, pdata in all_profiles.items():
                if pid in recent_set:
                    continue
                lbl = _label_for(pid, pdata)
                self.profile_combo.addItem(lbl, pid)
                self._profile_label_to_id[lbl] = pid
                completer_labels.append(lbl)

            self._profile_completer_model.setStringList(completer_labels)

            target_idx = self.profile_combo.findData(prev) if prev else -1
            if target_idx < 0:
                for i in range(self.profile_combo.count()):
                    if isinstance(self.profile_combo.itemData(i), str):
                        target_idx = i
                        break
            if target_idx >= 0:
                self.profile_combo.setCurrentIndex(target_idx)
                self.profile_combo.setEditText(self.profile_combo.itemText(target_idx))
        finally:
            self.profile_combo.blockSignals(False)

    def set_locked(self, locked: bool) -> None:
        self._locked = bool(locked)
        for w in (
            self.edit_profile_btn,
            self.add_patch_btn,
            self.remove_patch_btn,
            self.new_group_btn,
            self.rename_group_btn,
            self.del_group_btn,
            self.curve_combo,
            self.add_chase_step_btn,
        ):
            w.setEnabled(not locked)

    def bind_show(self, show: Show) -> None:
        self._cue = None
        self._chase_cue = None
        self._chase_preset = None
        self._chase_steps = []
        self._active_zone_id = None
        self._cue_dirty = False
        self._chase_dirty = False
        self._default_chase_id = None
        self._show = show
        self._selected_channels = []
        self.patch_table.blockSignals(True)
        self.patch_table.clearSelection()
        self.patch_table.blockSignals(False)
        self._refresh_profile_combo()
        if hasattr(self, "_chase_feedback_timer") and self._chase_feedback_timer is not None:
            if not self._chase_feedback_timer.isActive():
                self._chase_feedback_timer.start()
        self._refresh_patch_table()
        self._refresh_groups()
        self._refresh_zones()
        self._refresh_favorite_colors()
        self._compute_next_free_address()
        self.refresh_chase_targets()
        self._refresh_available_show_patches()
        if self.joystick_panel is not None:
            self.joystick_panel.bind_show(show)

    def bind_cue(self, cue: LightCue | ChaseCue | None) -> None:
        self._cue = cue if isinstance(cue, LightCue) else None
        self._chase_cue = cue if isinstance(cue, ChaseCue) else None
        self._cue_dirty = False
        self._chase_dirty = False
        self.update_cue_btn.setEnabled(False)
        self.update_chase_btn.setEnabled(False)
        self._updating_ui = True
        try:
            if isinstance(cue, LightCue):
                idx = self.curve_combo.findText(cue.fade_curve)
                if idx >= 0:
                    self.curve_combo.setCurrentIndex(idx)
                self.joy_arm_btn.setChecked(bool(getattr(cue, "joystick_armed", False)))
            elif isinstance(cue, ChaseCue):
                self._load_chase_into_editor(cue)
                self.refresh_chase_targets(select_id=cue.id)
                self.left_tabs.setCurrentIndex(2)
                self.joy_arm_btn.setChecked(False)
            else:
                self.joy_arm_btn.setChecked(False)
            self._load_selected_fixture_into_controls()
            self._refresh_zones()
        finally:
            self._updating_ui = False

    def _load_chase_into_editor(self, obj: ChaseCue | ChasePreset) -> None:
        self._chase_cue = obj if isinstance(obj, ChaseCue) else None
        self._chase_preset = obj if isinstance(obj, ChasePreset) else None
        self._chase_steps = [copy.deepcopy(st) for st in obj.steps]
        self.chase_step_dur_spin.setValue(int(obj.step_duration_ms))
        self.chase_xfade_spin.setValue(int(obj.crossfade_ms))
        if isinstance(obj, ChasePreset):
            self.chase_name_edit.setText(obj.name)
        self._refresh_chase_steps_list()

    def _all_chase_targets(self) -> list[ChaseCue | ChasePreset]:
        if self._show is None:
            return []
        cues: list[ChaseCue | ChasePreset] = [c for c in self._show.cues if isinstance(c, ChaseCue)]
        presets: list[ChaseCue | ChasePreset] = list(self._show.chase_presets)
        return presets + cues

    def refresh_chase_targets(self, select_id: str | None = None) -> None:
        prev_id = select_id if select_id is not None else self.chase_target_combo.currentData()
        targets = self._all_chase_targets()
        if self._default_chase_id and not any(t.id == self._default_chase_id for t in targets):
            self._default_chase_id = None

        new_items: list[tuple[str, str | None]] = []
        for t in targets:
            if isinstance(t, ChasePreset):
                lbl = f"{t.name} ({len(t.steps)} steps)"
            else:
                lbl = f"[Cue {t.number}] {t.name}" if t.number else f"[Cue] {t.name}"
            new_items.append((lbl, t.id))
        if not new_items:
            new_items.append(("(Empty Library)", None))

        existing_items = [
            (self.chase_target_combo.itemText(i), self.chase_target_combo.itemData(i))
            for i in range(self.chase_target_combo.count())
        ]
        if select_id is None and new_items == existing_items:
            return

        self.chase_target_combo.blockSignals(True)
        self.chase_target_combo.clear()
        for lbl, tid in new_items:
            self.chase_target_combo.addItem(lbl, tid)

        target_idx = 0
        if not targets:
            target_idx = 0
        elif select_id is not None:
            idx = self.chase_target_combo.findData(select_id)
            target_idx = idx if idx >= 0 else 0
        elif prev_id:
            idx = self.chase_target_combo.findData(prev_id)
            if idx >= 0:
                target_idx = idx
            elif self._default_chase_id:
                d_idx = self.chase_target_combo.findData(self._default_chase_id)
                target_idx = d_idx if d_idx >= 0 else 0
        elif self._default_chase_id:
            idx = self.chase_target_combo.findData(self._default_chase_id)
            target_idx = idx if idx >= 0 else 0

        self.chase_target_combo.setCurrentIndex(target_idx)
        self.chase_target_combo.blockSignals(False)
        self._sync_chase_default_btn()
        cur_id = self.chase_target_combo.currentData()
        cur_loaded_id = self._chase_cue.id if self._chase_cue else (self._chase_preset.id if self._chase_preset else None)
        if cur_id and cur_loaded_id != cur_id:
            obj = next((t for t in targets if t.id == cur_id), None)
            if obj is not None:
                self._updating_ui = True
                try:
                    self._load_chase_into_editor(obj)
                finally:
                    self._updating_ui = False

    def _sync_chase_default_btn(self) -> None:
        cur_id = self.chase_target_combo.currentData()
        self.chase_default_btn.blockSignals(True)
        self.chase_default_btn.setEnabled(cur_id is not None)
        self.chase_default_btn.setChecked(cur_id is not None and cur_id == self._default_chase_id)
        self.chase_default_btn.blockSignals(False)
        is_preset = self._show is not None and any(p.id == cur_id for p in self._show.chase_presets)
        self.del_chase_btn.setEnabled(is_preset and not self._locked)

    def _on_chase_target_changed(self) -> None:
        self._sync_chase_default_btn()
        cur_id = self.chase_target_combo.currentData()
        if cur_id is None:
            self._chase_cue = None
            self._chase_preset = None
            self._chase_dirty = False
            self.update_chase_btn.setEnabled(False)
            return
        if cur_id and self._show is not None:
            obj = next((t for t in self._all_chase_targets() if t.id == cur_id), None)
            if obj is not None:
                self._updating_ui = True
                try:
                    self._load_chase_into_editor(obj)
                    self._chase_dirty = False
                    self.update_chase_btn.setEnabled(False)
                finally:
                    self._updating_ui = False

    def _on_new_chase_clicked(self) -> None:
        if self._locked or self._show is None:
            return
        self._sync_active_preset_from_editor()
        idx = len(self._show.chase_presets) + 1
        preset = ChasePreset(
            id=uuid.uuid4().hex[:8],
            name=f"Chase {idx}",
            step_duration_ms=self.chase_step_dur_spin.value(),
            crossfade_ms=self.chase_xfade_spin.value(),
            fade_curve=self.curve_combo.currentText(),
            steps=[],
        )
        self._show.chase_presets.append(preset)
        self._updating_ui = True
        try:
            self._load_chase_into_editor(preset)
            self._chase_dirty = False
            self.update_chase_btn.setEnabled(False)
            self.refresh_chase_targets(select_id=preset.id)
        finally:
            self._updating_ui = False
        self.show_modified.emit()

    def _on_delete_chase_clicked(self) -> None:
        if self._locked or self._show is None:
            return
        cur_id = self.chase_target_combo.currentData()
        if not cur_id:
            return
        before = len(self._show.chase_presets)
        self._show.chase_presets = [p for p in self._show.chase_presets if p.id != cur_id]
        if len(self._show.chase_presets) == before:
            return
        self._chase_preset = None
        self._chase_steps.clear()
        self.refresh_chase_targets()
        if not self._all_chase_targets():
            self._refresh_chase_steps_list()
        self.show_modified.emit()

    def _on_chase_name_edited(self) -> None:
        if self._updating_ui or self._chase_preset is None or self._locked:
            return
        nm = self.chase_name_edit.text().strip()
        if nm and nm != self._chase_preset.name:
            self._chase_preset.name = nm
            self.refresh_chase_targets(select_id=self._chase_preset.id)
            self.show_modified.emit()

    def _sync_active_preset_from_editor(self) -> None:
        if self._show is None or self._chase_cue is not None:
            return
        if self._chase_preset is None and self._chase_steps:
            nm = self.chase_name_edit.text().strip() or f"Chase {len(self._show.chase_presets) + 1}"
            self._chase_preset = ChasePreset(
                id=uuid.uuid4().hex[:8],
                name=nm,
                step_duration_ms=self.chase_step_dur_spin.value(),
                crossfade_ms=self.chase_xfade_spin.value(),
                fade_curve=self.curve_combo.currentText(),
                steps=[copy.deepcopy(st) for st in self._chase_steps],
            )
            self._show.chase_presets.append(self._chase_preset)
            self.refresh_chase_targets(select_id=self._chase_preset.id)
            self.show_modified.emit()
        elif self._chase_preset is not None:
            self._chase_preset.steps = [copy.deepcopy(st) for st in self._chase_steps]
            self._chase_preset.step_duration_ms = self.chase_step_dur_spin.value()
            self._chase_preset.crossfade_ms = self.chase_xfade_spin.value()
            self._chase_preset.fade_curve = self.curve_combo.currentText()
            self.refresh_chase_targets(select_id=self._chase_preset.id)
            self.show_modified.emit()

    def _poll_chase_slider_feedback(self) -> None:
        self._sync_preview_chase_visual()
        if not self.isVisible() or self._show is None or not self._selected_channels:
            return
        ch_num = self._selected_channels[0]
        has_chase = self._artnet.has_active_chases()
        joy_fov = self._artnet.get_followspot_override(ch_num)
        if not has_chase and not joy_fov:
            return
        fx = next((f for f in self._show.patch if f.channel_num == ch_num), None)
        profile = self._artnet.profiles.get(fx.profile_id) if fx else None
        if fx is None or not profile:
            return

        if not has_chase and joy_fov:
            ridden: set[str] = set()
            if self._joystick_engine is not None and self._show is not None:
                for js_slot in self._show.joystick_slots or []:
                    if isinstance(js_slot, dict) and js_slot.get("id"):
                        if ch_num in self._joystick_engine.resolve_slot_channels(js_slot):
                            ridden |= self._joystick_engine.runtime_for(str(js_slot["id"])).live_slider_params
            self._updating_ui = True
            try:
                pan = joy_fov.get("pan_16bit")
                tilt = joy_fov.get("tilt_16bit")
                if pan is not None and tilt is not None:
                    pan_i = max(0, min(65535, int(pan)))
                    tilt_i = max(0, min(65535, int(tilt)))
                    self.stage_pad.set_pan_tilt(pan_i, tilt_i)
                    self._set_pan_tilt_spins(pan_i, tilt_i)
                buf = self._artnet.snapshot_universe(fx.universe)
                base = max(0, int(fx.dmx_address) - 1)
                buf_dim: int | None = None
                buf_rgb: dict[int, int] = {}
                buf_extra: dict[int, int] = {}
                for ch_def in profile.get("channels", []):
                    off_i = int(ch_def.get("offset", 0))
                    idx_i = base + off_i
                    if not (0 <= idx_i < 512):
                        continue
                    role_i = str(ch_def.get("role", "raw"))
                    if role_i in DIMMER_ROLES:
                        buf_dim = int(buf[idx_i])
                    elif role_i in COLOR_INDEX_BY_ROLE:
                        buf_rgb[COLOR_INDEX_BY_ROLE[role_i]] = int(buf[idx_i])
                    elif off_i in self._extra_sliders:
                        buf_extra[off_i] = int(buf[idx_i])

                dim = joy_fov.get("dimmer_force", joy_fov.get("dimmer"))
                if dim is None:
                    dim = buf_dim
                if dim is not None and "dimmer" not in ridden:
                    self._dimmer_slider.setValue(max(0, min(255, int(dim))))
                rgb = joy_fov.get("rgbwauv")
                cnames = ("red", "green", "blue", "white", "amber", "uv")
                if isinstance(rgb, (list, tuple)) and len(rgb) >= 3:
                    for idx, sl in enumerate(self._rgbwauv_sliders):
                        if idx < len(rgb) and f"color:{cnames[idx]}" not in ridden:
                            sl.setValue(max(0, min(255, int(rgb[idx]))))
                    self._sync_wheel_from_rgb(int(rgb[0]), int(rgb[1]), int(rgb[2]))
                elif buf_rgb:
                    for idx, sl in enumerate(self._rgbwauv_sliders):
                        if idx in buf_rgb and f"color:{cnames[idx]}" not in ridden:
                            sl.setValue(max(0, min(255, int(buf_rgb[idx]))))
                    self._sync_wheel_from_rgb(
                        self._rgbwauv_sliders[0].value(),
                        self._rgbwauv_sliders[1].value(),
                        self._rgbwauv_sliders[2].value(),
                    )
                extra_by_role = joy_fov.get("extra_channels") or {}
                raw_ch = joy_fov.get("raw_channels") or {}
                for ch_def in profile.get("channels", []):
                    off = int(ch_def.get("offset", 0))
                    if off not in self._extra_sliders:
                        continue
                    role = str(ch_def.get("role", "raw"))
                    if f"role:{role}:{off}" in ridden:
                        continue
                    val = raw_ch.get(str(off))
                    if val is None and role in extra_by_role:
                        val = extra_by_role[role]
                    if val is None:
                        val = buf_extra.get(off)
                    if val is not None:
                        sl, _ed = self._extra_sliders[off]
                        sl.setValue(max(0, min(255, int(val))))
            finally:
                self._updating_ui = False
            return
        buf = self._artnet.snapshot_universe(fx.universe)
        base = max(0, int(fx.dmx_address) - 1)
        dim_val: int | None = None
        rgb = [sl.value() for sl in self._rgbwauv_sliders]
        pan_c, pan_f, tilt_c, tilt_f = 128, 0, 64, 0
        has_pan = False
        extra_vals: dict[int, int] = {}
        for ch_def in profile.get("channels", []):
            off = int(ch_def.get("offset", 0))
            idx = base + off
            if not (0 <= idx < 512):
                continue
            v = buf[idx]
            role = str(ch_def.get("role", "raw"))
            if role in DIMMER_ROLES:
                dim_val = v
            elif role in COLOR_INDEX_BY_ROLE:
                rgb[COLOR_INDEX_BY_ROLE[role]] = v
            elif role == "pan_coarse":
                pan_c = v
                has_pan = True
            elif role == "pan_fine":
                pan_f = v
            elif role == "tilt_coarse":
                tilt_c = v
                has_pan = True
            elif role == "tilt_fine":
                tilt_f = v
            elif off in self._extra_sliders:
                extra_vals[off] = v

        self._updating_ui = True
        try:
            if dim_val is not None:
                self._dimmer_slider.setValue(dim_val)
            for idx, sl in enumerate(self._rgbwauv_sliders):
                sl.setValue(rgb[idx])
            self._sync_wheel_from_rgb(rgb[0], rgb[1], rgb[2])
            for off, v in extra_vals.items():
                sl, _ed = self._extra_sliders[off]
                sl.setValue(v)
            if has_pan:
                pan16 = (pan_c << 8) | pan_f
                tilt16 = (tilt_c << 8) | tilt_f
                self.stage_pad.set_pan_tilt(pan16, tilt16)
                self._set_pan_tilt_spins(pan16, tilt16)
        finally:
            self._updating_ui = False

    def _on_chase_default_toggled(self, checked: bool) -> None:
        cur_id = self.chase_target_combo.currentData()
        self._default_chase_id = cur_id if (checked and cur_id) else None

    def _resolve_target_chase(self) -> ChaseCue | ChasePreset | None:
        if self._show is None:
            return None
        targets = self._all_chase_targets()
        if not targets:
            return None
        if self._default_chase_id:
            pinned = next((t for t in targets if t.id == self._default_chase_id), None)
            if pinned is not None:
                return pinned
        if self.chase_target_combo.count() > 0:
            cur_id = self.chase_target_combo.currentData()
            if cur_id is None:
                return None
            sel = next((t for t in targets if t.id == cur_id), None)
            if sel is not None:
                return sel
        return targets[0]

    def _flash_chase_step_added(self, count: int) -> None:
        self.add_chase_step_btn.setText(f"✓ Added (#{count})")
        self.add_chase_step_btn.setStyleSheet(
            "QPushButton { background-color: #1E5631; color: #E6ECE8; border: 1px solid #50C878; font-weight: 700; }"
        )
        QTimer.singleShot(1100, self._reset_chase_step_btn_visual)

    def _reset_chase_step_btn_visual(self) -> None:
        self.add_chase_step_btn.setText("+ Chase Step")
        self.add_chase_step_btn.setStyleSheet("")

    def _sync_preview_chase_visual(self) -> None:
        active = self._artnet.has_active_chases()
        if active:
            if self.preview_chase_btn.text() != "● Previewing...":
                self.preview_chase_btn.setText("● Previewing...")
                self.preview_chase_btn.setStyleSheet(
                    "QPushButton { background-color: #1E5631; color: #50C878; border: 1px solid #50C878; font-weight: 700; }"
                )
        else:
            if self.preview_chase_btn.text() != "▶ Preview Chase":
                self.preview_chase_btn.setText("▶ Preview Chase")
                self.preview_chase_btn.setStyleSheet("")

    def _on_quick_add_chase_step(self) -> None:
        if self._locked:
            return
        target = self._resolve_target_chase()
        if target is None:
            before = len(self._chase_steps)
            self._chase_add_step()
            if len(self._chase_steps) > before:
                self._flash_chase_step_added(len(self._chase_steps))
            return
        if len(target.steps) >= 100:
            return
        states = self._snapshot_active_fixture_states()
        if not states:
            return
        target.steps.append(states)
        self._updating_ui = True
        try:
            self._load_chase_into_editor(target)
            self.refresh_chase_targets(select_id=target.id)
            if self._chase_steps:
                self.chase_steps_list.setCurrentRow(len(self._chase_steps) - 1)
        finally:
            self._updating_ui = False
        if isinstance(target, ChaseCue):
            self.update_chase_requested.emit(target)
        else:
            self.show_modified.emit()
        self._flash_chase_step_added(len(target.steps))

    def _preview_chase_clicked(self) -> None:
        if not self._chase_steps:
            return
        self._artnet.clear_live_overrides()
        self._artnet.trigger_chase_cue(
            "__preview_chase__",
            self._chase_steps,
            step_duration_ms=self.chase_step_dur_spin.value(),
            crossfade_ms=self.chase_xfade_spin.value(),
            fade_curve=self.curve_combo.currentText(),
        )
        self._sync_preview_chase_visual()

    def _stop_chase_clicked(self) -> None:
        self._artnet.stop_cue("__preview_chase__")
        self._sync_preview_chase_visual()

    def _refresh_chase_steps_list(self) -> None:
        cur = self.chase_steps_list.currentRow()
        self.chase_steps_list.blockSignals(True)
        self.chase_steps_list.clear()
        for idx, st in enumerate(self._chase_steps):
            self.chase_steps_list.addItem(f"Step {idx + 1} ({len(st)} ch)")
        if self._chase_steps:
            self.chase_steps_list.setCurrentRow(max(0, min(cur, len(self._chase_steps) - 1)))
        self.chase_steps_list.blockSignals(False)
        self.left_tabs.setTabText(2, f"Chases ({len(self._chase_steps)})" if self._chase_steps else "Chases")
        self._refresh_chase_step_channels(self.chase_steps_list.currentRow())

    def _refresh_chase_step_channels(self, row: int) -> None:
        self.chase_step_channels_list.blockSignals(True)
        self.chase_step_channels_list.clear()
        if not (0 <= row < len(self._chase_steps)):
            self.chase_step_channels_list.blockSignals(False)
            return
        patch_map = {fx.channel_num: fx for fx in self._show.patch} if self._show else {}
        sel_set = set(self._selected_channels)
        for ch_key in sorted(self._chase_steps[row].keys(), key=lambda k: int(k) if str(k).isdigit() else 9999):
            try:
                ch_num = int(ch_key)
            except ValueError:
                continue
            fx = patch_map.get(ch_num)
            label = f"Ch {ch_num} — {fx.label}" if fx else f"Ch {ch_num}"
            it = QListWidgetItem(label)
            it.setData(Qt.UserRole, ch_num)
            if ch_num in sel_set:
                it.setSelected(True)
            self.chase_step_channels_list.addItem(it)
        self.chase_step_channels_list.blockSignals(False)

    def _on_chase_step_channel_selected(self) -> None:
        row = self.chase_steps_list.currentRow()
        if not (0 <= row < len(self._chase_steps)):
            return
        ch_nums = [int(it.data(Qt.UserRole)) for it in self.chase_step_channels_list.selectedItems()]
        if not ch_nums:
            return
        self._select_patch_channels(ch_nums)
        st = self._chase_steps[row].get(str(ch_nums[0]))
        if st is not None:
            self._apply_state_to_controls(st)

    def _mark_chase_dirty(self) -> None:
        if self._updating_ui or self._locked:
            return
        if self._chase_cue is not None:
            self._chase_dirty = True
            self.update_chase_btn.setEnabled(True)
        else:
            self._sync_active_preset_from_editor()

    def _chase_add_step(self) -> None:
        if self._locked or len(self._chase_steps) >= 100:
            return
        states = self._snapshot_active_fixture_states()
        if not states:
            return
        self._chase_steps.append(states)
        self._refresh_chase_steps_list()
        self.chase_steps_list.setCurrentRow(len(self._chase_steps) - 1)
        self._mark_chase_dirty()

    def _chase_update_step(self) -> None:
        row = self.chase_steps_list.currentRow()
        if self._locked or not (0 <= row < len(self._chase_steps)):
            return
        states = self._snapshot_active_fixture_states()
        if not states:
            return
        self._chase_steps[row] = states
        self._refresh_chase_steps_list()
        self.chase_steps_list.setCurrentRow(row)
        self._mark_chase_dirty()

    def _chase_remove_step(self) -> None:
        row = self.chase_steps_list.currentRow()
        if self._locked or not (0 <= row < len(self._chase_steps)):
            return
        self._chase_steps.pop(row)
        self._refresh_chase_steps_list()
        self._mark_chase_dirty()

    def _chase_clear_steps(self) -> None:
        if self._locked:
            return
        self._chase_steps.clear()
        self._refresh_chase_steps_list()
        self._mark_chase_dirty()

    def _chase_preview_step(self, row: int) -> None:
        if not (0 <= row < len(self._chase_steps)):
            self._refresh_chase_step_channels(-1)
            return
        self._artnet.clear_live_overrides()
        step = self._chase_steps[row]
        for ch_key, st in step.items():
            try:
                self._artnet.set_live_override(int(ch_key), copy.deepcopy(st))
            except ValueError:
                continue
        self._refresh_chase_step_channels(row)
        target_ch: int | None = None
        if self._selected_channels and str(self._selected_channels[0]) in step:
            target_ch = self._selected_channels[0]
        elif step:
            first_key = next(iter(sorted(step.keys(), key=lambda k: int(k) if str(k).isdigit() else 9999)))
            if str(first_key).isdigit():
                target_ch = int(first_key)
                self._select_patch_channels([target_ch])
                self._refresh_chase_step_channels(row)
        if target_ch is not None and str(target_ch) in step:
            self._apply_state_to_controls(step[str(target_ch)])

    def _on_record_chase_clicked(self) -> None:
        if self._locked or not self._chase_steps:
            return
        steps_copy = [{str(k): dict(v) for k, v in st.items()} for st in self._chase_steps]
        cname = self.chase_name_edit.text().strip()
        self.record_chase_requested.emit(
            steps_copy,
            self.chase_step_dur_spin.value(),
            self.chase_xfade_spin.value(),
            self.curve_combo.currentText(),
            cname,
        )
        self.chase_name_edit.clear()

    def _on_update_chase_clicked(self) -> None:
        if self._chase_cue is None or self._locked or not self._chase_steps:
            return
        self._chase_cue.steps = [{str(k): dict(v) for k, v in st.items()} for st in self._chase_steps]
        self._chase_cue.step_duration_ms = self.chase_step_dur_spin.value()
        self._chase_cue.crossfade_ms = self.chase_xfade_spin.value()
        self._chase_cue.fade_curve = self.curve_combo.currentText()
        self._chase_dirty = False
        self.update_chase_btn.setEnabled(False)
        self.update_chase_requested.emit(self._chase_cue)

    def _open_profile_editor_for_id(self, pid: str) -> None:
        if self._locked or not pid:
            return
        existing = self._artnet.profiles.get(pid)
        if not existing:
            return
        dlg = FixtureProfileEditorDialog(existing_profile=existing, parent=self)
        dlg._existing_ids = set(self._artnet.profiles.keys())
        if dlg.exec() == QDialog.Accepted:
            profile = dlg.build_profile()
            self._artnet.register_profile(profile, persist=True)
            if self._show is not None:
                self._artnet.configure_from_show(self._show)
            self._record_recent_profile(profile["id"])
            self._refresh_profile_combo(select_id=profile["id"])
            self._refresh_patch_table()
            self._on_patch_selection_changed()
            self._compute_next_free_address()
            self.show_modified.emit()

    def _on_patch_cell_double_clicked(self, row: int, col: int) -> None:
        if self._show is None or self._locked or col != 2:
            return
        if 0 <= row < len(self._show.patch):
            self._open_profile_editor_for_id(self._show.patch[row].profile_id)

    def _edit_current_profile(self) -> None:
        if self._locked:
            return
        pid = self._current_profile_id()
        if pid:
            self._open_profile_editor_for_id(pid)

    def _fixture_groups_for_channel(self, channel_num: int) -> str:
        if self._show is None:
            return ""
        names = [g.name for g in self._show.fixture_groups if channel_num in g.channel_nums]
        return ", ".join(names)

    def _refresh_available_show_patches(self) -> None:
        if not hasattr(self, "import_show_bar"):
            return
        has_patch = bool(self._show and self._show.patch)
        self.import_show_bar.setVisible(not has_patch)
        if has_patch:
            return
        candidates: list[Path] = []
        seen: set[str] = set()
        raw_recent = QSettings("QCue", "ShowCue").value("recent_shows", []) or []
        if isinstance(raw_recent, str):
            raw_recent = [raw_recent]
        for p_str in raw_recent:
            p = Path(str(p_str))
            if p.is_file() and str(p.resolve()) not in seen:
                seen.add(str(p.resolve()))
                candidates.append(p)
        for folder in (Path.cwd(), Path(__file__).resolve().parent.parent):
            if folder.is_dir():
                for p in sorted(folder.glob("*.cueshow")):
                    if p.is_file() and str(p.resolve()) not in seen:
                        seen.add(str(p.resolve()))
                        candidates.append(p)

        self.import_show_combo.clear()
        for p in candidates:
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                patch = data.get("patch") or []
                if not patch:
                    continue
                sname = str(data.get("show_name") or p.stem).strip()
                self.import_show_combo.addItem(f"{sname} ({len(patch)} fixtures) — {p.name}", str(p))
            except (OSError, ValueError, TypeError):
                continue
        has_any = self.import_show_combo.count() > 0
        self.load_show_patch_btn.setEnabled(has_any)
        if not has_any:
            self.import_show_combo.addItem("No saved shows with patches found", "")

    def _load_patch_from_selected_show(self) -> None:
        path = str(self.import_show_combo.currentData() or "").strip()
        if not path:
            return
        try:
            if self.import_patch_and_groups(path):
                self._refresh_available_show_patches()
        except Exception as exc:
            QMessageBox.warning(self, "Import Patch Failed", f"Could not load patch:\n{exc}")

    def _refresh_patch_table(self) -> None:
        if hasattr(self, "import_show_bar"):
            self.import_show_bar.setVisible(not bool(self._show and self._show.patch))
        if self._show is None:
            return
        self.patch_table.blockSignals(True)
        try:
            self.patch_table.setRowCount(len(self._show.patch))
            for r, fx in enumerate(self._show.patch):
                ch_item = QTableWidgetItem(str(fx.channel_num))
                ch_item.setFlags(ch_item.flags() & ~Qt.ItemIsEditable)
                prof = self._artnet.profiles.get(fx.profile_id)
                prof_item = QTableWidgetItem(_format_profile_label(fx.profile_id, prof))
                prof_item.setFlags(prof_item.flags() & ~Qt.ItemIsEditable)
                grp_item = QTableWidgetItem(self._fixture_groups_for_channel(fx.channel_num))
                grp_item.setFlags(grp_item.flags() & ~Qt.ItemIsEditable)
                self.patch_table.setItem(r, 0, ch_item)
                self.patch_table.setItem(r, 1, QTableWidgetItem(fx.label))
                self.patch_table.setItem(r, 2, prof_item)
                self.patch_table.setItem(r, 3, QTableWidgetItem(str(fx.universe)))
                self.patch_table.setItem(r, 4, QTableWidgetItem(str(fx.dmx_address)))
                self.patch_table.setItem(r, 5, grp_item)
            if self._show.patch and not self._selected_channels:
                self.patch_table.selectRow(0)
        finally:
            self.patch_table.blockSignals(False)
        if self._show.patch and not self._selected_channels:
            self._on_patch_selection_changed()
        if getattr(self, "joystick_panel", None) is not None:
            self.joystick_panel._refresh_target_combo()

    def _on_patch_item_changed(self, item: QTableWidgetItem) -> None:
        if self._show is None or self._locked:
            return
        r = item.row()
        c = item.column()
        if not (0 <= r < len(self._show.patch)):
            return
        fx = self._show.patch[r]
        changed = False
        self.patch_table.blockSignals(True)
        try:
            if c == 1:
                new_label = item.text().strip() or f"Fixture {fx.channel_num}"
                if new_label != fx.label:
                    fx.label = new_label
                    changed = True
                item.setText(fx.label)
            elif c == 3:
                try:
                    new_uni = max(0, min(32767, int(item.text().strip())))
                except ValueError:
                    new_uni = fx.universe
                if new_uni != fx.universe:
                    fp = self._profile_footprint(fx.profile_id)
                    conflict = self._find_patch_conflict(new_uni, fx.dmx_address, fp, ignore_channel=fx.channel_num)
                    if conflict is not None:
                        c_fp = self._profile_footprint(conflict.profile_id)
                        item.setText(str(fx.universe))
                        QMessageBox.warning(
                            self,
                            "DMX Address Conflict",
                            f"Cannot move '{fx.label}' to U{new_uni}.{fx.dmx_address} ({fp} ch):\n"
                            f"Overlaps with '{conflict.label}' (Ch {conflict.channel_num}) at "
                            f"U{conflict.universe}.{conflict.dmx_address}–{conflict.dmx_address + c_fp - 1}.",
                        )
                    else:
                        fx.universe = new_uni
                        changed = True
                item.setText(str(fx.universe))
            elif c == 4:
                try:
                    new_addr = max(1, min(512, int(item.text().strip())))
                except ValueError:
                    new_addr = fx.dmx_address
                if new_addr != fx.dmx_address:
                    fp = self._profile_footprint(fx.profile_id)
                    if new_addr + fp - 1 > 512:
                        item.setText(str(fx.dmx_address))
                        QMessageBox.warning(
                            self,
                            "DMX Address Out of Range",
                            f"'{fx.label}' needs {fp} channels — address {new_addr} exceeds DMX 512 "
                            f"(max start address is {513 - fp}).",
                        )
                    else:
                        conflict = self._find_patch_conflict(fx.universe, new_addr, fp, ignore_channel=fx.channel_num)
                        if conflict is not None:
                            c_fp = self._profile_footprint(conflict.profile_id)
                            item.setText(str(fx.dmx_address))
                            QMessageBox.warning(
                                self,
                                "DMX Address Conflict",
                                f"Cannot move '{fx.label}' to U{fx.universe}.{new_addr}–{new_addr + fp - 1}:\n"
                                f"Overlaps with '{conflict.label}' (Ch {conflict.channel_num}) at "
                                f"U{conflict.universe}.{conflict.dmx_address}–{conflict.dmx_address + c_fp - 1}.",
                            )
                        else:
                            fx.dmx_address = new_addr
                            changed = True
                item.setText(str(fx.dmx_address))
        finally:
            self.patch_table.blockSignals(False)
        if changed:
            self._artnet.configure_from_show(self._show)
            self._refresh_groups()
            self.show_modified.emit()

    def _refresh_groups(self, select_group_id: str | None = None) -> None:
        prev_id = select_group_id
        if prev_id is None and self.groups_list.currentItem():
            prev_id = self.groups_list.currentItem().data(Qt.UserRole)

        self.groups_list.blockSignals(True)
        self.groups_list.clear()
        self.quick_group_combo.clear()
        if self._show is None:
            self.groups_list.blockSignals(False)
            return
        target_row = 0
        for idx, grp in enumerate(self._show.fixture_groups):
            item = QListWidgetItem(grp.name)
            item.setFlags(item.flags() | Qt.ItemIsEditable)
            item.setData(Qt.UserRole, grp.id)
            item.setToolTip(f"{grp.name} ({len(grp.channel_nums)} fixtures) — double-click to rename")
            self.groups_list.addItem(item)
            self.quick_group_combo.addItem(grp.name, grp.id)
            if grp.id == prev_id:
                target_row = idx
        if self._show.fixture_groups:
            self.groups_list.setCurrentRow(target_row)
        self.groups_list.blockSignals(False)
        self._refresh_group_members()
        if getattr(self, "joystick_panel", None) is not None:
            self.joystick_panel._refresh_target_combo()

    def _current_group(self) -> FixtureGroup | None:
        if self._show is None:
            return None
        item = self.groups_list.currentItem()
        if item is None:
            return None
        gid = item.data(Qt.UserRole)
        return next((g for g in self._show.fixture_groups if g.id == gid), None)

    def _refresh_group_members(self) -> None:
        self.group_checklist.blockSignals(True)
        self.group_checklist.clear()
        grp = self._current_group()
        if grp is None or self._show is None:
            self.group_membership_label.setText("Membership: (select a group)")
            self.group_checklist.blockSignals(False)
            return
        self.group_membership_label.setText(f"Membership — '{grp.name}' ({len(grp.channel_nums)}):")

        # Populate 1-click checkable membership list for ALL patched fixtures
        for fx in self._show.patch:
            prof = self._artnet.profiles.get(fx.profile_id)
            prof_disp = _format_profile_label(fx.profile_id, prof)
            chk_item = QListWidgetItem(
                f"{fx.label} (Ch {fx.channel_num} • U{fx.universe}.{fx.dmx_address} • {prof_disp})"
            )
            chk_item.setFlags(chk_item.flags() | Qt.ItemIsUserCheckable)
            chk_item.setCheckState(Qt.Checked if fx.channel_num in grp.channel_nums else Qt.Unchecked)
            chk_item.setData(Qt.UserRole, fx.channel_num)
            if fx.channel_num in self._selected_channels:
                chk_item.setSelected(True)
            self.group_checklist.addItem(chk_item)
        self.group_checklist.blockSignals(False)

    def _on_group_checklist_selection_changed(self) -> None:
        if self._show is None:
            return
        ch_nums = [int(it.data(Qt.UserRole)) for it in self.group_checklist.selectedItems()]
        if ch_nums:
            self._select_patch_channels(ch_nums)

    def _on_group_checklist_changed(self, item: QListWidgetItem) -> None:
        grp = self._current_group()
        if grp is None or self._locked:
            return
        ch_num = int(item.data(Qt.UserRole))
        if item.checkState() == Qt.Checked:
            if ch_num not in grp.channel_nums:
                grp.channel_nums.append(ch_num)
        else:
            grp.channel_nums = [c for c in grp.channel_nums if c != ch_num]
        self._refresh_groups(select_group_id=grp.id)
        self._refresh_patch_table()
        self.show_modified.emit()

    def _quick_add_selected_to_group(self) -> None:
        if self._show is None or self._locked or not self._selected_channels:
            return
        gid = self.quick_group_combo.currentData()
        grp = next((g for g in self._show.fixture_groups if g.id == gid), None)
        if grp is None:
            return
        for ch_num in self._selected_channels:
            if ch_num not in grp.channel_nums:
                grp.channel_nums.append(ch_num)
        self._refresh_groups(select_group_id=grp.id)
        self._refresh_patch_table()
        self.show_modified.emit()

    def _quick_remove_selected_from_group(self) -> None:
        if self._show is None or self._locked or not self._selected_channels:
            return
        gid = self.quick_group_combo.currentData()
        grp = next((g for g in self._show.fixture_groups if g.id == gid), None)
        if grp is None:
            return
        sel_set = set(self._selected_channels)
        grp.channel_nums = [c for c in grp.channel_nums if c not in sel_set]
        self._refresh_groups(select_group_id=grp.id)
        self._refresh_patch_table()
        self.show_modified.emit()

    def _create_group(self) -> None:
        if self._show is None or self._locked:
            return
        name, ok = QInputDialog.getText(self, "New Fixture Group", "Group Name:")
        if not ok or not name.strip():
            return
        gid = f"grp-{uuid.uuid4().hex[:6]}"
        grp = FixtureGroup(id=gid, name=name.strip(), channel_nums=list(self._selected_channels))
        self._show.fixture_groups.append(grp)
        self._refresh_groups(select_group_id=gid)
        self._refresh_patch_table()
        self.show_modified.emit()

    def _on_group_item_changed(self, item: QListWidgetItem) -> None:
        if self._show is None or self._locked:
            return
        gid = item.data(Qt.UserRole)
        grp = next((g for g in self._show.fixture_groups if g.id == gid), None)
        if grp is None:
            return
        new_name = item.text().strip()
        if not new_name:
            self._refresh_groups(select_group_id=grp.id)
            return
        if new_name != grp.name:
            grp.name = new_name
            self._refresh_groups(select_group_id=grp.id)
            self._refresh_patch_table()
            self.show_modified.emit()

    def _rename_group(self) -> None:
        item = self.groups_list.currentItem()
        if item is not None and not self._locked:
            self.groups_list.editItem(item)

    def _delete_group(self) -> None:
        grp = self._current_group()
        if grp is None or self._show is None or self._locked:
            return
        self._show.fixture_groups = [g for g in self._show.fixture_groups if g.id != grp.id]
        self._refresh_groups()
        self._refresh_patch_table()
        self.show_modified.emit()

    def _assign_selected_to_group(self) -> None:
        grp = self._current_group()
        if grp is None or self._locked or not self._selected_channels:
            return
        for ch_num in self._selected_channels:
            if ch_num not in grp.channel_nums:
                grp.channel_nums.append(ch_num)
        self._refresh_groups(select_group_id=grp.id)
        self._refresh_patch_table()
        self.show_modified.emit()

    def _select_patch_channels(self, ch_nums: list[int] | set[int]) -> None:
        if self._show is None or not ch_nums:
            return
        wanted = set(ch_nums)
        sel = self.patch_table.selectionModel()
        model = self.patch_table.model()
        self.patch_table.blockSignals(True)
        try:
            self.patch_table.clearSelection()
            for r, fx in enumerate(self._show.patch):
                if fx.channel_num in wanted:
                    sel.select(model.index(r, 0), QItemSelectionModel.Select | QItemSelectionModel.Rows)
        finally:
            self.patch_table.blockSignals(False)
        self._on_patch_selection_changed()

    def _select_group_fixtures(self) -> None:
        grp = self._current_group()
        if grp is None or self._show is None or not grp.channel_nums:
            return
        self._select_patch_channels(grp.channel_nums)

    def _refresh_zones(self) -> None:
        while self.zone_row.count():
            item = self.zone_row.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        if self._show is None:
            return
        sel_keys = [str(ch) for ch in self._selected_channels]
        cols = 4
        for c in range(cols):
            self.zone_row.setColumnStretch(c, 1)
        btn_font = QFont(self.font())
        btn_font.setPixelSize(10)
        fm = QFontMetrics(btn_font)
        for idx, zone in enumerate(self._show.zones):
            btn = QPushButton()
            btn.setCheckable(True)
            btn.setChecked(zone.id == self._active_zone_id)
            btn.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
            fpos = getattr(zone, "fixture_positions", None) or {}
            has_sel = bool(sel_keys) and all(k in fpos for k in sel_keys)
            has_some = bool(sel_keys) and any(k in fpos for k in sel_keys)
            if has_sel:
                btn.setStyleSheet(
                    "QPushButton { font-size: 10px; padding: 2px 3px; background-color: #1e3a5f; border: 1px solid #50C878; color: #dbeafe; }"
                    "QPushButton:checked { background-color: #1d4ed8; border: 1px solid #50C878; color: #ffffff; }"
                    "QPushButton:hover { background-color: #254b7a; border-color: #50C878; }"
                )
            else:
                btn.setStyleSheet(
                    "QPushButton { font-size: 10px; padding: 2px 3px; background-color: #172b45; border: 1px solid #2c4e78; color: #c7d9f0; }"
                    "QPushButton:checked { background-color: #1e3a5f; border: 1px solid #f59e0b; color: #fde68a; }"
                    "QPushButton:hover { background-color: #254b7a; border-color: #f59e0b; }"
                )
            elided = fm.elidedText(zone.name, Qt.ElideRight, 62)
            btn.setText(elided)
            saved_cnt = len(fpos)
            if saved_cnt > 0:
                status = "all selected saved" if has_sel else ("partial selection saved" if has_some else f"{saved_cnt} fixture(s) saved")
                btn.setToolTip(f"{zone.name}\n{saved_cnt} fixture position(s) stored ({status})")
            else:
                btn.setToolTip(f"{zone.name}\nGlobal fallback: Pan {zone.pan_16bit}, Tilt {zone.tilt_16bit}")
            btn.clicked.connect(
                lambda _checked=False, p=zone.pan_16bit, t=zone.tilt_16bit, zid=zone.id: self._apply_zone(p, t, zid)
            )
            self.zone_row.addWidget(btn, idx // cols, idx % cols)

    def _capture_selected_fixture_positions(self) -> dict[str, dict[str, int]]:
        """Capture each selected fixture's current 16-bit Pan/Tilt for Position Palette storage."""
        out: dict[str, dict[str, int]] = {}
        fallback_pan = int(self.stage_pad.pan_16bit)
        fallback_tilt = int(self.stage_pad.tilt_16bit)
        for ch_num in self._selected_channels:
            ch_key = str(ch_num)
            ov = self._artnet.get_live_override(ch_num)
            if ov and ov.get("pan_16bit") is not None and ov.get("tilt_16bit") is not None:
                p, t = int(ov["pan_16bit"]), int(ov["tilt_16bit"])
            elif len(self._selected_channels) == 1:
                p, t = fallback_pan, fallback_tilt
            else:
                try:
                    p, t = self._artnet.get_fixture_current_pan_tilt(ch_num)
                except Exception:
                    p, t = fallback_pan, fallback_tilt
            out[ch_key] = {"pan_16bit": max(0, min(65535, p)), "tilt_16bit": max(0, min(65535, t))}
        return out

    def _current_zone(self) -> StageZone | None:
        if self._show is None or not self._show.zones:
            return None
        if self._active_zone_id:
            z = next((zn for zn in self._show.zones if zn.id == self._active_zone_id), None)
            if z is not None:
                return z
        return self._show.zones[0]

    def _add_zone_preset(self) -> None:
        if self._show is None or self._locked:
            return
        name, ok = QInputDialog.getText(
            self,
            "Add Moving Head Preset",
            "Preset Name:",
            text=f"Preset {len(self._show.zones) + 1}",
        )
        if not ok or not name.strip():
            return
        fpos = self._capture_selected_fixture_positions()
        z = StageZone(
            id=uuid.uuid4().hex[:8],
            name=name.strip(),
            pan_16bit=int(self.stage_pad.pan_16bit),
            tilt_16bit=int(self.stage_pad.tilt_16bit),
            fixture_positions=fpos,
        )
        self._show.zones.append(z)
        self._active_zone_id = z.id
        self._refresh_zones()
        self.show_modified.emit()

    def _update_zone_preset(self) -> None:
        z = self._current_zone()
        if z is None or self._locked:
            return
        fpos = self._capture_selected_fixture_positions()
        if not isinstance(getattr(z, "fixture_positions", None), dict):
            z.fixture_positions = {}
        if fpos:
            z.fixture_positions.update(fpos)
        if len(self._selected_channels) <= 1:
            z.pan_16bit = int(self.stage_pad.pan_16bit)
            z.tilt_16bit = int(self.stage_pad.tilt_16bit)
        self._active_zone_id = z.id
        self._refresh_zones()
        self.show_modified.emit()

    def _rename_zone_preset(self) -> None:
        z = self._current_zone()
        if z is None or self._locked:
            return
        name, ok = QInputDialog.getText(self, "Rename Moving Head Preset", "Preset Name:", text=z.name)
        if ok and name.strip():
            z.name = name.strip()
            self._active_zone_id = z.id
            self._refresh_zones()
            self.show_modified.emit()

    def _remove_zone_preset(self) -> None:
        z = self._current_zone()
        if z is None or self._show is None or self._locked:
            return
        self._show.zones = [zn for zn in self._show.zones if zn.id != z.id]
        self._active_zone_id = self._show.zones[0].id if self._show.zones else None
        self._refresh_zones()
        self.show_modified.emit()

    def _profile_footprint(self, profile_id: str) -> int:
        prof = self._artnet.profiles.get(profile_id)
        if not prof:
            return 1
        return max(1, len(prof.get("channels") or []) or int(prof.get("footprint") or 1))

    def _find_patch_conflict(
        self, uni: int, addr: int, footprint: int, ignore_channel: int | None = None
    ) -> PatchedFixture | None:
        if self._show is None:
            return None
        fp = max(1, int(footprint))
        end_addr = addr + fp - 1
        for other in self._show.patch:
            if ignore_channel is not None and other.channel_num == ignore_channel:
                continue
            if other.universe != uni:
                continue
            o_fp = self._profile_footprint(other.profile_id)
            o_start = other.dmx_address
            o_end = o_start + o_fp - 1
            if not (end_addr < o_start or addr > o_end):
                return other
        return None

    def _find_next_free_dmx(self, uni: int, footprint: int, start_from: int = 1) -> int | None:
        if self._show is None:
            return None
        fp = max(1, int(footprint))
        occupied: set[int] = set()
        for fx in self._show.patch:
            if fx.universe == uni:
                fx_fp = self._profile_footprint(fx.profile_id)
                for ch in range(fx.dmx_address, min(513, fx.dmx_address + fx_fp)):
                    occupied.add(ch)
        for addr in range(max(1, start_from), 513 - fp + 1):
            if all(ch not in occupied for ch in range(addr, addr + fp)):
                return addr
        return None

    def _compute_next_free_address(self) -> None:
        if self._show is None:
            return
        uni = self.uni_spin.value()
        pid = self._current_profile_id()
        fp = self._profile_footprint(pid) if pid else 1
        free_addr = self._find_next_free_dmx(uni, fp)
        self.addr_spin.blockSignals(True)
        self.addr_spin.setValue(free_addr if free_addr is not None else 1)
        self.addr_spin.blockSignals(False)

    def _on_addr_editing_finished(self) -> None:
        if self.label_edit.text().strip():
            self._add_patched_fixture()

    def _add_patched_fixture(self) -> None:
        if self._show is None or self._locked:
            return
        pid = self._current_profile_id()
        if not pid:
            return
        self._record_recent_profile(pid)
        uni = self.uni_spin.value()
        fp = self._profile_footprint(pid) if pid else 1
        qty = self.qty_spin.value() if hasattr(self, "qty_spin") else 1
        addr_offset = fp
        if qty > 1:
            addr_offset, ok = QInputDialog.getInt(
                self,
                "Batch Fixture Address Offset",
                f"DMX address offset between {qty} fixtures (footprint: {fp} ch):\n"
                f"Example: 10 patches at 1, 11, 21, …\n"
                f"Values smaller than the footprint automatically skip occupied channels.",
                10,
                1,
                512,
                1,
            )
            if not ok:
                return
        base_label = self.label_edit.text().strip()
        next_ch = max((fx.channel_num for fx in self._show.patch), default=0) + 1
        req_addr = self.addr_spin.value()

        added = 0
        for i in range(qty):
            if i == 0:
                addr = req_addr
                occupied = {
                    ch
                    for fx in self._show.patch
                    if fx.universe == uni
                    for ch in range(
                        fx.dmx_address,
                        min(513, fx.dmx_address + max(1, int(self._artnet.profiles.get(fx.profile_id, {}).get("footprint", 1)))),
                    )
                }
                if any(ch in occupied for ch in range(addr, min(513, addr + fp))) or addr + fp - 1 > 512:
                    found = self._find_next_free_dmx(uni, fp)
                    if found is None:
                        break
                    addr = found
            else:
                found = self._find_next_free_dmx(uni, fp, start_from=req_addr + addr_offset)
                if found is None:
                    found = self._find_next_free_dmx(uni, fp)
                if found is None:
                    break
                addr = found
            req_addr = addr
            label = (f"{base_label} {i + 1}" if qty > 1 else base_label) if base_label else f"Fixture {next_ch}"
            self._show.patch.append(
                PatchedFixture(channel_num=next_ch, label=label, profile_id=pid, universe=uni, dmx_address=addr)
            )
            next_ch += 1
            added += 1

        if added < qty:
            QMessageBox.warning(
                self,
                "Universe Full",
                f"Only added {added} of {qty} fixture(s) — not enough free DMX addresses left in Universe {uni}.",
            )
        if added > 0:
            self.label_edit.clear()
            if hasattr(self, "qty_spin"):
                self.qty_spin.setValue(1)
            self._artnet.configure_from_show(self._show)
            self._refresh_profile_combo(select_id=pid)
            self._refresh_patch_table()
            self._compute_next_free_address()
            self.show_modified.emit()

    def _remove_selected_fixtures(self) -> None:
        if self._show is None or self._locked:
            return
        rows = sorted({idx.row() for idx in self.patch_table.selectedIndexes()}, reverse=True)
        removed_chs = set()
        for r in rows:
            if 0 <= r < len(self._show.patch):
                removed_chs.add(self._show.patch.pop(r).channel_num)
        for grp in self._show.fixture_groups:
            grp.channel_nums = [c for c in grp.channel_nums if c not in removed_chs]
        self._artnet.configure_from_show(self._show)
        self._refresh_patch_table()
        self._refresh_groups()
        self._compute_next_free_address()
        self.show_modified.emit()

    def _selected_fixtures_have_color(self) -> bool:
        """Return True if any selected fixture's profile has at least one color channel."""
        if self._show is None or not self._selected_channels:
            return False
        color_roles = {"red", "green", "blue", "white", "amber", "uv"}
        for ch_num in self._selected_channels:
            fx = next((f for f in self._show.patch if f.channel_num == ch_num), None)
            prof = self._artnet.profiles.get(fx.profile_id) if fx else None
            if prof:
                for ch in prof.get("channels", []):
                    if str(ch.get("role", "")).lower() in color_roles:
                        return True
        return False

    def _on_patch_selection_changed(self) -> None:
        if self._show is None:
            return
        rows = sorted({idx.row() for idx in self.patch_table.selectedIndexes()})
        self._selected_channels = [
            self._show.patch[r].channel_num for r in rows if 0 <= r < len(self._show.patch)
        ]
        sel_set = set(self._selected_channels)
        self.group_checklist.blockSignals(True)
        for i in range(self.group_checklist.count()):
            it = self.group_checklist.item(i)
            it.setSelected(int(it.data(Qt.UserRole)) in sel_set)
        self.group_checklist.blockSignals(False)
        has_color = self._selected_fixtures_have_color()
        self.hsv_wheel.setVisible(has_color)
        self.hsv_wheel.setEnabled(has_color)
        self._update_core_slider_visibility()
        self._rebuild_extra_channel_sliders()
        self._load_selected_fixture_into_controls()
        self._refresh_zones()
        if self.locate_btn.isChecked():
            self._artnet.set_locate_channels(set(self._selected_channels))
        if getattr(self, "joystick_panel", None) is not None:
            self.joystick_panel._refresh_target_parameters()

    @staticmethod
    def _make_ellipsized_slider_label(text: str, width: int = 72, on_click=None) -> QLabel:
        lbl = _ClickableParamLabel(text) if on_click is not None else QLabel()
        lbl.setFixedWidth(width)
        lbl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        tip = f"{text} — Click to extract parameter & value for Joystick mapping" if on_click is not None else text
        lbl.setToolTip(tip)
        lbl.setText(lbl.fontMetrics().elidedText(text, Qt.ElideRight, width - 2))
        if on_click is not None and isinstance(lbl, _ClickableParamLabel):
            lbl.setStyleSheet(
                "QLabel { color: #D7E2DA; padding-right: 2px; }"
                "QLabel:hover { color: #50C878; text-decoration: underline; }"
            )
            lbl.clicked.connect(on_click)
        return lbl

    def _on_param_label_clicked(
        self, param_key: str, label: str, slider: QSlider, lbl_widget: QLabel | None = None
    ) -> None:
        val = int(slider.value())
        target_lbl = lbl_widget
        if target_lbl is None:
            core_key = param_key.split(":", 1)[1] if param_key.startswith("color:") else param_key
            pair = self._core_slider_rows.get(core_key)
            if pair is not None:
                target_lbl = pair[0]
        if target_lbl is not None:
            target_lbl.setStyleSheet("QLabel { color: #F59E0B; font-weight: 700; padding-right: 2px; }")
            def _reset_lbl(lbl=target_lbl) -> None:
                try:
                    import shiboken6
                    if shiboken6.isValid(lbl):
                        lbl.setStyleSheet(
                            "QLabel { color: #D7E2DA; padding-right: 2px; }"
                            "QLabel:hover { color: #50C878; text-decoration: underline; }"
                        )
                except Exception:
                    pass
            QTimer.singleShot(900, _reset_lbl)
        self.parameter_selected.emit(param_key, label, val)

    def read_current_param_value(self, param_key: str) -> int | None:
        """Read current slider value (0-255) matching param_key for Joystick 'Slider' ride mode."""
        if param_key == "dimmer":
            return int(self._dimmer_slider.value())
        cnames = ("red", "green", "blue", "white", "amber", "uv")
        if param_key.startswith("color:"):
            cname = param_key.split(":", 1)[1].lower()
            if cname in cnames:
                return int(self._rgbwauv_sliders[cnames.index(cname)].value())
        if param_key.startswith("role:"):
            parts = param_key.split(":")
            off_s = parts[2] if len(parts) > 2 else ""
            if off_s.isdigit() and int(off_s) in self._extra_sliders:
                return int(self._extra_sliders[int(off_s)][0].value())
            role_target = parts[1] if len(parts) > 1 else ""
            if role_target and self._show is not None and self._selected_channels:
                fx = next((f for f in self._show.patch if f.channel_num == self._selected_channels[0]), None)
                prof = self._artnet.profiles.get(fx.profile_id) if fx else None
                if prof:
                    for ch_def in prof.get("channels", []):
                        if str(ch_def.get("role", "")) == role_target:
                            off = int(ch_def.get("offset", 0))
                            if off in self._extra_sliders:
                                return int(self._extra_sliders[off][0].value())
        return None

    def available_dmx_parameters(self, channel_num: int | None = None) -> list[tuple[str, str, int]]:
        """Return [(param_key, label, current_val)] for the pinned or currently selected fixture."""
        target_ch = channel_num
        if target_ch is None and self._selected_channels:
            target_ch = self._selected_channels[0]
        params: list[tuple[str, str, int]] = []
        fx = next((f for f in self._show.patch if f.channel_num == target_ch), None) if (self._show and target_ch is not None) else None
        prof = self._artnet.profiles.get(fx.profile_id) if fx else None
        if prof is None:
            params.append(("dimmer", "Dimmer", int(self._dimmer_slider.value())))
            for idx, cname in enumerate(("Red", "Green", "Blue", "White", "Amber", "UV")):
                params.append((f"color:{cname.lower()}", cname, int(self._rgbwauv_sliders[idx].value())))
            return params

        has_dim = bool(prof.get("virtual_dimmer", False))
        cnames = ("red", "green", "blue", "white", "amber", "uv")
        seen_keys: set[str] = set()
        for ch_def in prof.get("channels", []):
            role = str(ch_def.get("role", "raw"))
            off = int(ch_def.get("offset", 0))
            lbl = str(ch_def.get("label", role))
            if role in DIMMER_ROLES:
                if "dimmer" not in seen_keys:
                    seen_keys.add("dimmer")
                    params.append(("dimmer", "Dimmer", int(self._dimmer_slider.value())))
                has_dim = True
            elif role in COLOR_ROLES:
                pk = f"color:{role}"
                if pk not in seen_keys:
                    seen_keys.add(pk)
                    cur_v = int(self._rgbwauv_sliders[cnames.index(role)].value())
                    params.append((pk, role.capitalize() if role != "uv" else "UV", cur_v))
            elif role not in PAN_TILT_ROLES:
                pk = f"role:{role}:{off}"
                cur_v = int(self._extra_sliders[off][0].value()) if off in self._extra_sliders else int(ch_def.get("default", 0))
                params.append((pk, lbl, cur_v))
        if has_dim and "dimmer" not in seen_keys:
            params.insert(0, ("dimmer", "Dimmer", int(self._dimmer_slider.value())))
        return params

    def _update_core_slider_visibility(self) -> None:
        if not self._core_slider_rows:
            return
        if self._show is None or not self._selected_channels:
            for lbl, rw in self._core_slider_rows.values():
                lbl.setVisible(True)
                rw.setVisible(True)
            return
        has_dimmer = False
        present_colors: set[str] = set()
        for ch_num in self._selected_channels:
            fx = next((f for f in self._show.patch if f.channel_num == ch_num), None)
            prof = self._artnet.profiles.get(fx.profile_id) if fx else None
            if not prof:
                continue
            if bool(prof.get("virtual_dimmer", False)):
                has_dimmer = True
            for ch in prof.get("channels", []):
                role = str(ch.get("role", "")).lower()
                if role in DIMMER_ROLES:
                    has_dimmer = True
                elif role in COLOR_ROLES:
                    present_colors.add(role)
        dim_lbl, dim_rw = self._core_slider_rows["dimmer"]
        dim_lbl.setVisible(has_dimmer)
        dim_rw.setVisible(has_dimmer)
        for color_key in ("red", "green", "blue", "white", "amber", "uv"):
            lbl, rw = self._core_slider_rows[color_key]
            show_c = color_key in present_colors
            lbl.setVisible(show_c)
            rw.setVisible(show_c)

    def _rebuild_extra_channel_sliders(self) -> None:
        while self.extra_form.rowCount():
            self.extra_form.removeRow(0)
        self._extra_sliders.clear()

        if self._show is None or not self._selected_channels:
            return

        fx = next((f for f in self._show.patch if f.channel_num == self._selected_channels[0]), None)
        profile = self._artnet.profiles.get(fx.profile_id) if fx else None
        if not profile:
            return

        extra_defs = [
            c
            for c in profile.get("channels", [])
            if c.get("role") not in (DIMMER_ROLES | COLOR_ROLES | PAN_TILT_ROLES)
        ]
        if not extra_defs:
            return

        for ch_def in extra_defs:
            offset = int(ch_def.get("offset", 0))
            role = str(ch_def.get("role", "raw"))
            label = str(ch_def.get("label", f"Ch {offset + 1}"))
            dval = int(ch_def.get("default", 0))
            sl = self._make_dmx_slider(dval)
            sl.setMinimumWidth(40)
            sl.setValue(dval)
            row_w = self._make_channel_slider_row(sl)
            edit = self._slider_inputs.pop()[0]
            self._extra_sliders[offset] = (sl, edit)
            sl.valueChanged.connect(
                lambda v, ed=edit: self._on_extra_slider_changed(v, ed)
            )
            pk = f"role:{role}:{offset}"
            lbl_w = self._make_ellipsized_slider_label(
                label,
                on_click=lambda k=pk, nm=label, s=sl: self._on_param_label_clicked(k, nm, s),
            )
            self.extra_form.addRow(lbl_w, row_w)

    def _on_extra_slider_changed(self, value: int, val_lbl: QLineEdit) -> None:
        val_lbl.blockSignals(True)
        val_lbl.setText(str(value))
        val_lbl.blockSignals(False)
        if self._updating_ui:
            return
        self._commit_controls_to_cue_and_live()

    def _on_locate_toggled(self, checked: bool) -> None:
        if checked:
            self._artnet.set_locate_channels(set(self._selected_channels))
        else:
            self._artnet.set_locate_channels(set())

    def _on_grand_master_changed(self, value: int) -> None:
        self.gm_label.setText(f"Grand Master: {value}%")
        self._artnet.set_grand_master(value / 100.0)

    def _on_fade_changed(self) -> None:
        if self._updating_ui or self._cue is None or self._locked:
            return
        self._mark_cue_dirty()

    def _on_pad_joystick_toggled(self, checked: bool) -> None:
        if self._updating_ui or self._cue is None or self._locked:
            return
        self._cue.joystick_armed = bool(checked)
        self.update_cue_requested.emit(self._cue)

    def _merge_followspot_into_state(self, ch_num: int, base_state: dict[str, Any]) -> dict[str, Any]:
        """Overlay active Joystick followspot channels onto a fixture state dict."""
        fov = self._artnet.get_followspot_override(ch_num)
        if not fov:
            return dict(base_state)
        st = copy.deepcopy(dict(base_state))
        if fov.get("pan_16bit") is not None:
            st["pan_16bit"] = int(fov["pan_16bit"])
        if fov.get("tilt_16bit") is not None:
            st["tilt_16bit"] = int(fov["tilt_16bit"])
        dim = fov.get("dimmer_force", fov.get("dimmer"))
        if dim is not None:
            st["dimmer"] = int(dim)
        if isinstance(fov.get("rgbwauv"), (list, tuple)):
            st["rgbwauv"] = list(fov["rgbwauv"])
        if fov.get("extra_channels") or fov.get("raw_channels"):
            merged_raw = dict(st.get("raw_channels") or {})
            for ok, ov in (fov.get("raw_channels") or {}).items():
                merged_raw[str(ok)] = int(ov)
            if self._show is not None and fov.get("extra_channels"):
                ex = fov["extra_channels"]
                fx = next((f for f in self._show.patch if f.channel_num == ch_num), None)
                prof = self._artnet.profiles.get(fx.profile_id) if fx else None
                if prof:
                    for ch_def in prof.get("channels", []):
                        role = str(ch_def.get("role", ""))
                        if role in ex:
                            merged_raw[str(int(ch_def.get("offset", 0)))] = int(ex[role])
            st["raw_channels"] = merged_raw
        return st

    def _mark_cue_dirty(self) -> None:
        if self._cue is not None and not self._locked:
            self._cue_dirty = True
            self.update_cue_btn.setEnabled(True)

    def _apply_state_to_controls(self, st: dict[str, Any]) -> None:
        self._updating_ui = True
        try:
            self._dimmer_slider.setValue(int(st.get("dimmer", 0) or 0))
            rgb = list(st.get("rgbwauv") or [])
            while len(rgb) < 6:
                rgb.append(0)
            for idx, s in enumerate(self._rgbwauv_sliders):
                s.setValue(max(0, min(255, int(rgb[idx]))))
            self._sync_wheel_from_rgb(int(rgb[0]), int(rgb[1]), int(rgb[2]))

            raw_ch = st.get("raw_channels") or {}
            for offset, (sl, lbl) in self._extra_sliders.items():
                v = max(0, min(255, int(raw_ch.get(str(offset), 0))))
                sl.setValue(v)
                lbl.setText(str(v))

            pan = st.get("pan_16bit")
            tilt = st.get("tilt_16bit")
            if pan is not None and tilt is not None:
                self.stage_pad.set_pan_tilt(pan, tilt)
                self._set_pan_tilt_spins(pan, tilt)
            else:
                hp = getattr(self, "_home_pan", 32768)
                ht = getattr(self, "_home_tilt", 16384)
                self.stage_pad.set_pan_tilt(hp, ht)
                self._set_pan_tilt_spins(hp, ht)
        finally:
            self._updating_ui = False

    def _load_selected_fixture_into_controls(self) -> None:
        if not self._selected_channels:
            return
        ch_num = self._selected_channels[0]
        ch_key = str(ch_num)
        if self._cue is not None:
            live = self._artnet.get_live_override(ch_num) if getattr(self, "_cue_dirty", False) else None
            st = live if live else self._cue.fixture_states.get(ch_key, {})
        else:
            st = self._artnet.get_live_override(ch_num)
        st = self._merge_followspot_into_state(ch_num, st)
        self._apply_state_to_controls(st)

    def _has_virtual_dimmer_selected(self) -> bool:
        if self._show is None:
            return False
        for ch_num in self._selected_channels:
            fx = next((f for f in self._show.patch if f.channel_num == ch_num), None)
            prof = self._artnet.profiles.get(fx.profile_id) if fx else None
            if prof and bool(prof.get("virtual_dimmer", False)):
                return True
        return False

    def _on_hsv_picked(self, hue_deg: float, sat: float) -> None:
        self.hsv_wheel.set_hs(hue_deg, sat)
        rgbwauv = hsv_to_rgbwauv(hue_deg, sat, 1.0)
        self._updating_ui = True
        try:
            if self._dimmer_slider.value() == 0 and self._has_virtual_dimmer_selected():
                self._dimmer_slider.setValue(255)
            for idx, val in enumerate(rgbwauv):
                self._rgbwauv_sliders[idx].setValue(val)
        finally:
            self._updating_ui = False
        self._commit_controls_to_cue_and_live()
        self._update_match_color_button()

    def _current_wheel_hex(self) -> str:
        c = QColor.fromHsvF(
            (float(self.hsv_wheel._hue) % 360.0) / 360.0,
            max(0.0, min(1.0, float(self.hsv_wheel._sat))),
            1.0,
        )
        return c.name()

    def _update_match_color_button(self) -> None:
        btn = getattr(self, "match_color_btn", None)
        if btn is None:
            return
        if btn.isChecked():
            hx = self._current_wheel_hex()
            col = QColor(hx)
            fg = "#111111" if col.lightness() > 140 else "#FFFFFF"
            border = col.lighter(130).name()
            btn.setStyleSheet(
                f"QPushButton {{ background-color: {hx}; color: {fg}; border: 1px solid {border}; "
                "border-radius: 4px; padding: 2px 6px; font-weight: 700; font-size: 11px; }"
                f"QPushButton:hover {{ background-color: {col.lighter(112).name()}; }}"
            )
        else:
            btn.setStyleSheet(
                "QPushButton { background-color: #23262b; color: #9aa0a6; border: 1px solid #3d424a; "
                "border-radius: 4px; padding: 2px 6px; font-weight: 600; font-size: 11px; }"
                "QPushButton:hover { background-color: #2f333a; color: #e8eef8; }"
            )

    def _sync_wheel_from_rgb(self, r: int, g: int, b: int) -> None:
        r_c, g_c, b_c = max(0, min(255, r)), max(0, min(255, g)), max(0, min(255, b))
        if r_c == 0 and g_c == 0 and b_c == 0:
            self.hsv_wheel.set_hs(0.0, 0.0)
            self._update_match_color_button()
            return
        h, s, _v, _a = QColor(r_c, g_c, b_c).getHsvF()
        self.hsv_wheel.set_hs(0.0 if h < 0.0 else h * 360.0, max(0.0, s))
        self._update_match_color_button()

    def _on_slider_edited(self) -> None:
        if self._updating_ui:
            return
        r, g, b = (self._rgbwauv_sliders[i].value() for i in range(3))
        self._sync_wheel_from_rgb(r, g, b)
        self._commit_controls_to_cue_and_live()

    def _load_home_pan_tilt(self) -> None:
        settings = QSettings("QCue", "ShowCue")
        raw_p = settings.value("stage_pad/home_pan", None)
        raw_t = settings.value("stage_pad/home_tilt", None)
        if raw_p is not None and raw_t is not None:
            try:
                self._home_pan = max(0, min(65535, int(raw_p)))
                self._home_tilt = max(0, min(65535, int(raw_t)))
                self._artnet.set_home_pan_tilt(self._home_pan, self._home_tilt)
            except (TypeError, ValueError):
                self._home_pan = 32768
                self._home_tilt = 16384
        else:
            self._home_pan = 32768
            self._home_tilt = 16384
        self.stage_pad.set_pan_tilt(self._home_pan, self._home_tilt)
        self._set_pan_tilt_spins(self._home_pan, self._home_tilt)
        inv_h = str(settings.value("stage_pad/invert_h", "false")).lower() in ("1", "true", "yes")
        inv_v = str(settings.value("stage_pad/invert_v", "false")).lower() in ("1", "true", "yes")
        self.invert_h_chk.blockSignals(True)
        self.invert_v_chk.blockSignals(True)
        self.invert_h_chk.setChecked(inv_h)
        self.invert_v_chk.setChecked(inv_v)
        self.invert_h_chk.blockSignals(False)
        self.invert_v_chk.blockSignals(False)
        self.stage_pad.set_invert(inv_h, inv_v)

    def _on_pad_invert_toggled(self) -> None:
        inv_h = self.invert_h_chk.isChecked()
        inv_v = self.invert_v_chk.isChecked()
        settings = QSettings("QCue", "ShowCue")
        settings.setValue("stage_pad/invert_h", inv_h)
        settings.setValue("stage_pad/invert_v", inv_v)
        self.stage_pad.set_invert(inv_h, inv_v)

    def _save_home_pan_tilt(self) -> None:
        pan = self.pan_spin.value()
        tilt = self.tilt_spin.value()
        self._home_pan = pan
        self._home_tilt = tilt
        settings = QSettings("QCue", "ShowCue")
        settings.setValue("stage_pad/home_pan", pan)
        settings.setValue("stage_pad/home_tilt", tilt)
        self._artnet.set_home_pan_tilt(pan, tilt)
        self.home_pt_btn.setText("Saved")
        QTimer.singleShot(1200, lambda: self.home_pt_btn.setText("Home"))

    def _go_to_home_pan_tilt(self) -> None:
        self.stage_pad.set_pan_tilt(self._home_pan, self._home_tilt)
        self._set_pan_tilt_spins(self._home_pan, self._home_tilt)
        self._commit_controls_to_cue_and_live(pan_tilt=(self._home_pan, self._home_tilt))

    def _home_pt_context_menu(self, pos) -> None:
        menu = QMenu(self.home_pt_btn)
        go_act = menu.addAction(f"Go to Home ({self._home_pan}, {self._home_tilt})")
        reset_act = menu.addAction("Reset Home to Default (32768, 16384)")
        chosen = menu.exec(self.home_pt_btn.mapToGlobal(pos))
        if chosen is go_act:
            self.stage_pad.set_pan_tilt(self._home_pan, self._home_tilt)
            self._set_pan_tilt_spins(self._home_pan, self._home_tilt)
            self._commit_controls_to_cue_and_live(pan_tilt=(self._home_pan, self._home_tilt))
        elif chosen is reset_act:
            self._home_pan = 32768
            self._home_tilt = 16384
            settings = QSettings("QCue", "ShowCue")
            settings.remove("stage_pad/home_pan")
            settings.remove("stage_pad/home_tilt")
            self._artnet.set_home_pan_tilt(None, None)
            self.stage_pad.set_pan_tilt(32768, 16384)
            self._set_pan_tilt_spins(32768, 16384)

    def _set_pan_tilt_spins(self, pan: int, tilt: int) -> None:
        self.pan_spin.blockSignals(True)
        self.tilt_spin.blockSignals(True)
        self.pan_spin.setValue(max(0, min(65535, int(pan))))
        self.tilt_spin.setValue(max(0, min(65535, int(tilt))))
        self.pan_spin.blockSignals(False)
        self.tilt_spin.blockSignals(False)

    def _on_pan_tilt_spin_changed(self) -> None:
        if self._updating_ui:
            return
        pan = self.pan_spin.value()
        tilt = self.tilt_spin.value()
        self.stage_pad.set_pan_tilt(pan, tilt)
        self._commit_controls_to_cue_and_live(pan_tilt=(pan, tilt))

    def _on_stage_pad_moved(self, pan: int, tilt: int) -> None:
        self._set_pan_tilt_spins(pan, tilt)
        if self._updating_ui:
            return
        self._commit_controls_to_cue_and_live(pan_tilt=(pan, tilt))

    def _apply_zone(self, pan: int, tilt: int, zone_id: str) -> None:
        self._active_zone_id = zone_id
        zone = (
            next((z for z in self._show.zones if z.id == zone_id), None)
            if self._show is not None
            else None
        )
        fpos = (getattr(zone, "fixture_positions", None) or {}) if zone is not None else {}
        primary_pan, primary_tilt = int(pan), int(tilt)
        auto_saved = False
        if self._selected_channels:
            dimmer = self._dimmer_slider.value()
            rgbwauv = [s.value() for s in self._rgbwauv_sliders]
            extra_raw = {str(offset): sl.value() for offset, (sl, _lbl) in self._extra_sliders.items()}
            if zone is not None and not isinstance(getattr(zone, "fixture_positions", None), dict):
                zone.fixture_positions = {}
            for idx, ch_num in enumerate(self._selected_channels):
                ch_key = str(ch_num)
                saved = fpos.get(ch_key)
                if isinstance(saved, dict) and "pan_16bit" in saved and "tilt_16bit" in saved:
                    fx_pan, fx_tilt = int(saved["pan_16bit"]), int(saved["tilt_16bit"])
                else:
                    fx_pan, fx_tilt = int(pan), int(tilt)
                    if zone is not None:
                        ov_cur = self._artnet.get_live_override(ch_num)
                        if ov_cur and ov_cur.get("pan_16bit") is not None and ov_cur.get("tilt_16bit") is not None:
                            cur_p, cur_t = int(ov_cur["pan_16bit"]), int(ov_cur["tilt_16bit"])
                        else:
                            cur_p, cur_t = int(self.stage_pad.pan_16bit), int(self.stage_pad.tilt_16bit)
                        fx_pan, fx_tilt = cur_p, cur_t
                        zone.fixture_positions[ch_key] = {"pan_16bit": cur_p, "tilt_16bit": cur_t}
                        auto_saved = True
                if idx == 0:
                    primary_pan, primary_tilt = fx_pan, fx_tilt
                base_src = (
                    self._artnet.get_live_override(ch_num)
                    if (getattr(self, "_cue_dirty", False) and self._artnet.get_live_override(ch_num))
                    else (self._cue.fixture_states.get(ch_key, {}) if self._cue else {})
                )
                existing = dict(base_src)
                existing["pan_16bit"] = fx_pan
                existing["tilt_16bit"] = fx_tilt
                existing["zone_id"] = zone_id
                self._artnet.set_live_override(ch_num, existing)
            if self._cue is not None and not self._locked:
                self._mark_cue_dirty()
        self.stage_pad.set_pan_tilt(primary_pan, primary_tilt)
        self._set_pan_tilt_spins(primary_pan, primary_tilt)
        self._refresh_zones()
        if auto_saved:
            self.show_modified.emit()

    def _commit_controls_to_cue_and_live(
        self,
        pan_tilt: tuple[int, int] | None = None,
        zone_id: str | None = None,
        save_to_cue: bool = False,
    ) -> None:
        dimmer = self._dimmer_slider.value()
        rgbwauv = [s.value() for s in self._rgbwauv_sliders]
        extra_raw = {str(offset): sl.value() for offset, (sl, _lbl) in self._extra_sliders.items()}

        for ch_num in self._selected_channels:
            ch_key = str(ch_num)
            base_src = (
                self._artnet.get_live_override(ch_num)
                if (not save_to_cue and getattr(self, "_cue_dirty", False) and self._artnet.get_live_override(ch_num))
                else (self._cue.fixture_states.get(ch_key, {}) if self._cue else {})
            )
            existing = dict(base_src)
            existing["dimmer"] = dimmer
            existing["rgbwauv"] = rgbwauv
            if pan_tilt is not None:
                existing["pan_16bit"] = pan_tilt[0]
                existing["tilt_16bit"] = pan_tilt[1]
            if zone_id is not None:
                existing["zone_id"] = zone_id
            merged_raw = dict(existing.get("raw_channels") or {})
            merged_raw.update(extra_raw)
            existing["raw_channels"] = merged_raw

            if save_to_cue and self._cue is not None and not self._locked:
                self._cue.fixture_states[ch_key] = existing
            self._artnet.set_live_override(ch_num, existing)
        if not save_to_cue and self._cue is not None and not self._locked:
            self._mark_cue_dirty()

    def _snapshot_active_fixture_states(self) -> dict[str, dict[str, Any]]:
        states: dict[str, dict[str, Any]] = {}
        if self._cue is not None:
            for k, v in self._cue.fixture_states.items():
                states[str(k)] = copy.deepcopy(v)
        for k, v in self._artnet._live_overrides.items():
            states[str(k)] = copy.deepcopy(v)
        for k in list(self._artnet._followspot_overrides.keys()):
            states[str(k)] = self._merge_followspot_into_state(int(k), states.get(str(k), {}))
        if self._selected_channels:
            dimmer = self._dimmer_slider.value()
            rgbwauv = [s.value() for s in self._rgbwauv_sliders]
            extra_raw = {str(offset): sl.value() for offset, (sl, _lbl) in self._extra_sliders.items()}
            for ch_num in self._selected_channels:
                ch_key = str(ch_num)
                st = dict(states.get(ch_key, {}))
                st.setdefault("dimmer", dimmer)
                st.setdefault("rgbwauv", rgbwauv)
                if "pan_16bit" not in st:
                    st["pan_16bit"] = int(self.stage_pad.pan_16bit)
                    st["tilt_16bit"] = int(self.stage_pad.tilt_16bit)
                merged_raw = dict(st.get("raw_channels") or {})
                for ok, ov in extra_raw.items():
                    merged_raw.setdefault(ok, ov)
                st["raw_channels"] = merged_raw
                states[ch_key] = st
        return states

    def _snapshot_fixture_states_for_channels(self, channels: list[int]) -> dict[str, dict[str, Any]]:
        """Capture current live parameter values ONLY for the specified fixture channel numbers."""
        if not channels:
            return {}
        full_snapshot = self._snapshot_active_fixture_states()
        dimmer = self._dimmer_slider.value()
        rgbwauv = [s.value() for s in self._rgbwauv_sliders]
        extra_raw = {str(offset): sl.value() for offset, (sl, _lbl) in self._extra_sliders.items()}
        out: dict[str, dict[str, Any]] = {}
        for ch_num in channels:
            ch_key = str(int(ch_num))
            st = copy.deepcopy(full_snapshot.get(ch_key, {}))
            if not st and ch_num in self._selected_channels:
                st = {
                    "dimmer": dimmer,
                    "rgbwauv": list(rgbwauv),
                    "pan_16bit": int(self.stage_pad.pan_16bit),
                    "tilt_16bit": int(self.stage_pad.tilt_16bit),
                    "raw_channels": dict(extra_raw),
                }
            else:
                st.setdefault("dimmer", dimmer if ch_num in self._selected_channels else 0)
                st.setdefault("rgbwauv", list(rgbwauv) if ch_num in self._selected_channels else [0, 0, 0, 0, 0, 0])
            out[ch_key] = st
        return out

    def _show_special_context_menu(
        self, global_pos, channels: list[int], suggested_name: str
    ) -> None:
        if self._show is None or self._locked or not channels:
            return
        menu = QMenu(self)
        act_create = menu.addAction("Create Special LX…")
        add_sub = menu.addMenu("Add to Special LX")
        special_actions: dict[Any, str] = {}
        if self._show.special_lx_cues:
            for sp in self._show.special_lx_cues:
                act = add_sub.addAction(sp.name)
                special_actions[act] = sp.id
        else:
            empty_act = add_sub.addAction("(No Specials yet)")
            empty_act.setEnabled(False)

        chosen = menu.exec(global_pos)
        if chosen is None:
            return
        states = self._snapshot_fixture_states_for_channels(channels)
        if not states:
            return
        if chosen is act_create:
            row_color = self._current_wheel_hex() if self.match_color_btn.isChecked() else None
            self.create_special_requested.emit(states, suggested_name, row_color)
        elif chosen in special_actions:
            self.add_to_special_requested.emit(special_actions[chosen], states)

    def _on_patch_context_menu(self, pos) -> None:
        if self._show is None or self._locked:
            return
        item = self.patch_table.itemAt(pos)
        if item is not None and not item.isSelected():
            self.patch_table.clearSelection()
            self.patch_table.selectRow(item.row())
        rows = sorted({idx.row() for idx in self.patch_table.selectionModel().selectedRows()})
        channels: list[int] = []
        labels: list[str] = []
        for r in rows:
            ch_it = self.patch_table.item(r, 0)
            lbl_it = self.patch_table.item(r, 1)
            if ch_it is not None:
                try:
                    channels.append(int(ch_it.text()))
                except ValueError:
                    pass
            if lbl_it is not None and lbl_it.text().strip():
                labels.append(lbl_it.text().strip())
        if not channels:
            return
        suggested = labels[0] if len(labels) == 1 else "Special LX"
        self._show_special_context_menu(self.patch_table.viewport().mapToGlobal(pos), channels, suggested)

    def _on_groups_context_menu(self, pos) -> None:
        if self._show is None or self._locked:
            return
        item = self.groups_list.itemAt(pos)
        if item is None:
            return
        self.groups_list.setCurrentItem(item)
        gid = item.data(Qt.UserRole)
        grp = next((g for g in self._show.fixture_groups if g.id == gid), None)
        if grp is None or not grp.channel_nums:
            return
        self._show_special_context_menu(
            self.groups_list.viewport().mapToGlobal(pos),
            list(grp.channel_nums),
            grp.name.strip() or "Special LX",
        )

    def _on_group_checklist_context_menu(self, pos) -> None:
        if self._show is None or self._locked:
            return
        item = self.group_checklist.itemAt(pos)
        if item is not None and not item.isSelected():
            self.group_checklist.clearSelection()
            item.setSelected(True)
        channels: list[int] = []
        labels: list[str] = []
        for it in self.group_checklist.selectedItems():
            ch_val = it.data(Qt.UserRole)
            if ch_val is not None:
                ch_int = int(ch_val)
                channels.append(ch_int)
                fx = next((f for f in self._show.patch if f.channel_num == ch_int), None)
                if fx is not None and fx.label.strip():
                    labels.append(fx.label.strip())
        if not channels:
            return
        suggested = labels[0] if len(labels) == 1 else "Special LX"
        self._show_special_context_menu(
            self.group_checklist.viewport().mapToGlobal(pos), channels, suggested
        )

    def _on_record_cue_clicked(self) -> None:
        if self._locked:
            return
        states = self._snapshot_active_fixture_states()
        custom_name = self.record_name_edit.text().strip()
        self.last_recorded_row_color = (
            self._current_wheel_hex() if self.match_color_btn.isChecked() else None
        )
        self.record_cue_requested.emit(states, 0, self.curve_combo.currentText(), custom_name)
        self.record_name_edit.clear()

    def _on_update_cue_clicked(self) -> None:
        if self._cue is None or self._locked:
            return
        self.update_current_cue_from_controls()
        self._cue.fade_curve = self.curve_combo.currentText()
        self._cue.joystick_armed = bool(self.joy_arm_btn.isChecked())
        self._cue_dirty = False
        self.update_cue_btn.setEnabled(False)
        self.update_cue_requested.emit(self._cue)

    def update_current_cue_from_controls(self) -> bool:
        """Explicitly commit current slider/wheel/pad values into the selected LightCue."""
        if self._cue is None or self._locked:
            return False
        self._cue.joystick_armed = bool(self.joy_arm_btn.isChecked())
        for k, v in self._artnet._live_overrides.items():
            self._cue.fixture_states[str(k)] = copy.deepcopy(v)
        self._commit_controls_to_cue_and_live(save_to_cue=True)
        return True

    def export_patch_and_groups(self, dest_path: str | Path) -> None:
        """Export patched fixtures, custom profiles, and fixture groups as a re-importable JSON backup."""
        if self._show is None:
            return
        payload = {
            "show_name": self._show.show_name,
            "patch": [
                {
                    "channel_num": fx.channel_num,
                    "label": fx.label,
                    "profile_id": fx.profile_id,
                    "universe": fx.universe,
                    "dmx_address": fx.dmx_address,
                }
                for fx in self._show.patch
            ],
            "fixture_groups": [
                {"id": g.id, "name": g.name, "channel_nums": list(g.channel_nums)}
                for g in self._show.fixture_groups
            ],
            "custom_profiles": list(self._show.custom_profiles),
        }
        Path(dest_path).write_text(json.dumps(payload, indent=2), encoding="utf-8")

    def import_patch_and_groups(self, src_path: str | Path) -> bool:
        """Import a JSON patch backup (fixtures, groups, and custom profiles) into the current show."""
        if self._show is None or self._locked:
            return False
        raw = json.loads(Path(src_path).read_text(encoding="utf-8"))
        for cp in raw.get("custom_profiles", []) or []:
            if isinstance(cp, dict) and cp.get("id"):
                self._artnet.register_profile(cp, persist=True)
        new_patch: list[PatchedFixture] = []
        for item in raw.get("patch", []) or []:
            new_patch.append(
                PatchedFixture(
                    channel_num=int(item["channel_num"]),
                    label=str(item.get("label", f"Fixture {item['channel_num']}")),
                    profile_id=str(item.get("profile_id", "generic_dimmer_1ch")),
                    universe=int(item.get("universe", 0)),
                    dmx_address=int(item.get("dmx_address", 1)),
                )
            )
        new_groups: list[FixtureGroup] = []
        for grp in raw.get("fixture_groups", []) or []:
            new_groups.append(
                FixtureGroup(
                    id=str(grp.get("id") or uuid.uuid4().hex[:8]),
                    name=str(grp.get("name", "Group")),
                    channel_nums=[int(c) for c in grp.get("channel_nums", [])],
                )
            )
        self._show.patch = new_patch
        self._show.fixture_groups = new_groups
        self._artnet.configure_from_show(self._show)
        self._refresh_profile_combo()
        if hasattr(self, "_chase_feedback_timer") and self._chase_feedback_timer is not None:
            if not self._chase_feedback_timer.isActive():
                self._chase_feedback_timer.start()
        self._refresh_patch_table()
        self._refresh_groups()
        self._compute_next_free_address()
        self._on_patch_selection_changed()
        self.show_modified.emit()
        return True

    def export_patch_plot_csv(self, dest_path: str | Path) -> None:
        """Export a comprehensive theater lighting plot table (CSV)."""
        if self._show is None:
            return
        with Path(dest_path).open("w", newline="", encoding="utf-8") as fh:
            writer = csv.writer(fh)
            writer.writerow(
                [
                    "Channel",
                    "Label",
                    "Fixture Profile",
                    "Universe",
                    "DMX Start",
                    "DMX End",
                    "Footprint (Ch)",
                    "Channel Breakdown",
                    "Groups",
                ]
            )
            for fx in sorted(self._show.patch, key=lambda f: (f.universe, f.dmx_address, f.channel_num)):
                prof = self._artnet.profiles.get(fx.profile_id, {})
                chans = sorted(prof.get("channels", []), key=lambda c: int(c.get("offset", 0)))
                footprint = max(1, int(prof.get("footprint", len(chans) or 1)))
                dmx_end = min(512, fx.dmx_address + footprint - 1)
                breakdown = "; ".join(
                    f"+{int(c.get('offset', 0)) + 1}:{c.get('role', 'raw')}({c.get('label', '')})"
                    for c in chans
                )
                writer.writerow(
                    [
                        fx.channel_num,
                        fx.label,
                        prof.get("name", fx.profile_id),
                        fx.universe,
                        fx.dmx_address,
                        dmx_end,
                        footprint,
                        breakdown,
                        self._fixture_groups_for_channel(fx.channel_num),
                    ]
                )

    def _on_export_plot_csv(self) -> None:
        path, _ = QFileDialog.getSaveFileName(self, "Export Theater Plot Table", "lighting_plot.csv", "CSV (*.csv)")
        if path:
            self.export_patch_plot_csv(path)

    def _on_export_backup_json(self) -> None:
        path, _ = QFileDialog.getSaveFileName(self, "Export Patch Backup", "lighting_patch_backup.json", "JSON (*.json)")
        if path:
            self.export_patch_and_groups(path)

    def _on_import_backup_json(self) -> None:
        if self._locked:
            return
        path, _ = QFileDialog.getOpenFileName(self, "Import Patch Backup", "", "JSON (*.json)")
        if path:
            try:
                self.import_patch_and_groups(path)
            except Exception as exc:
                QMessageBox.warning(self, "Import Patch Failed", str(exc))
