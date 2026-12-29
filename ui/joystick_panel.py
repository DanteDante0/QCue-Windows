"""Joystick / Followspot sub-tab widget for LightingInspectorWidget."""

from __future__ import annotations

import copy
from typing import Any

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QBrush, QColor, QPainter, QPen
from PySide6.QtWidgets import (
    QCheckBox,
    QColorDialog,
    QComboBox,
    QDoubleSpinBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSlider,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from core.joystick_engine import WEB_REMOTE_DEVICE_ID, JoystickEngine
from core.joystick_profiles import (
    apply_profile_to_slot,
    default_color_steps,
    default_gobo_steps,
    default_hot_strobe,
    default_joystick_slot,
    delete_user_joystick_profile,
    load_joystick_profiles,
    save_user_joystick_profile,
    user_joystick_profile_ids,
)
from core.show_model import PatchedFixture, Show

UTILITY_TARGETS: list[tuple[str, str]] = [
    ("joystick_override", "★ Joystick Override (Lock/Unlock)"),
    ("hot_strobe", "★ Hot Strobe Trigger"),
    ("fine_hold", "★ Fine Speed (Hold)"),
    ("boost_hold", "★ Boost / Fast Speed (Hold)"),
    ("park_toggle", "★ Park / Freeze Spot"),
    ("home", "★ Return to Home"),
    ("color_next", "★ Color Palette: Next"),
    ("color_prev", "★ Color Palette: Prev"),
    ("gobo_next", "★ Gobo Step: Next"),
    ("gobo_prev", "★ Gobo Step: Prev"),
    ("zoom_in", "★ Zoom In (Hold)"),
    ("zoom_out", "★ Zoom Out (Hold)"),
    ("focus_in", "★ Focus + (Hold)"),
    ("focus_out", "★ Focus - (Hold)"),
    ("cue_go", "★ Trigger Cue GO"),
    ("cue_stop", "★ Trigger Stop / Panic"),
]

COMMON_INPUT_CODES: list[tuple[str, str]] = [
    ("btn:0", "Btn 0 (A / Cross)"),
    ("btn:1", "Btn 1 (B / Circle)"),
    ("btn:2", "Btn 2 (X / Square)"),
    ("btn:3", "Btn 3 (Y / Triangle)"),
    ("btn:4", "Btn 4 (LB / Create)"),
    ("btn:5", "Btn 5 (RB)"),
    ("btn:6", "Btn 6 (Back / Options)"),
    ("btn:7", "Btn 7 (Start / L3)"),
    ("btn:8", "Btn 8 (L3 / R3)"),
    ("btn:9", "Btn 9 (L1 / R3)"),
    ("btn:10", "Btn 10 (R1)"),
    ("hat:0:0,1", "D-Pad Up"),
    ("hat:0:0,-1", "D-Pad Down"),
    ("hat:0:1,0", "D-Pad Right"),
    ("hat:0,-1,0", "D-Pad Left"),
    ("axis:2", "Right Stick X (Axis 2)"),
    ("axis:3", "Right Stick Y (Axis 3)"),
    ("axis:4", "Left Trigger Slide (Axis 4)"),
    ("axis:5", "Right Trigger Slide (Axis 5)"),
    ("axis:4+", "Left Trigger Click (Axis 4+)"),
    ("axis:5+", "Right Trigger Click (Axis 5+)"),
]

CHANNEL_ROLES = [
    "strobe",
    "shutter",
    "color_macro",
    "gobo",
    "prism",
    "zoom",
    "focus",
    "auto_mode",
    "sound_mode",
    "program_speed",
    "raw",
]


class _StickVisualizerWidget(QWidget):
    """Compact live analog-stick & deadzone visualizer for Joystick calibration."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFixedSize(96, 96)
        self._raw_x = 0.0
        self._raw_y = 0.0
        self._shaped_x = 0.0
        self._shaped_y = 0.0
        self._deadzone = 0.10
        self._active = False
        self._override = False

    def set_state(
        self,
        raw_x: float,
        raw_y: float,
        shaped_x: float,
        shaped_y: float,
        deadzone: float,
        active: bool,
        override: bool,
    ) -> None:
        self._raw_x = max(-1.0, min(1.0, raw_x))
        self._raw_y = max(-1.0, min(1.0, raw_y))
        self._shaped_x = max(-1.0, min(1.0, shaped_x))
        self._shaped_y = max(-1.0, min(1.0, shaped_y))
        self._deadzone = max(0.01, min(0.45, deadzone))
        self._active = active
        self._override = override
        self.update()

    def paintEvent(self, _event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        cx = self.width() / 2.0
        cy = self.height() / 2.0
        r = min(cx, cy) - 6.0

        border_col = QColor("#F59E0B") if self._override else (QColor("#50C878") if self._active else QColor("#2A352D"))
        p.setBrush(QBrush(QColor("#0B0E0C")))
        p.setPen(QPen(border_col, 2))
        p.drawEllipse(int(cx - r), int(cy - r), int(r * 2), int(r * 2))

        p.setPen(QPen(QColor("#1F2A22"), 1))
        p.drawLine(int(cx - r), int(cy), int(cx + r), int(cy))
        p.drawLine(int(cx), int(cy - r), int(cx), int(cy + r))

        dz_r = max(2.0, self._deadzone * r)
        p.setBrush(QBrush(QColor(80, 200, 120, 24)))
        p.setPen(QPen(QColor("#3E5846"), 1, Qt.DashLine))
        p.drawEllipse(int(cx - dz_r), int(cy - dz_r), int(dz_r * 2), int(dz_r * 2))

        # Raw dot (muted)
        rx = cx + self._raw_x * r
        ry = cy + self._raw_y * r
        p.setBrush(QBrush(QColor("#6E7872")))
        p.setPen(Qt.NoPen)
        p.drawEllipse(int(rx - 3), int(ry - 3), 6, 6)

        # Shaped/eased dot
        sx = cx + self._shaped_x * r
        sy = cy + self._shaped_y * r
        dot_col = QColor("#F59E0B") if self._override else QColor("#50C878")
        p.setBrush(QBrush(dot_col))
        p.setPen(QPen(QColor("#FFFFFF"), 1.2))
        p.drawEllipse(int(sx - 5), int(sy - 5), 10, 10)


class JoystickPanelWidget(QWidget):
    """Configuration, calibration, profile library, and mapping tab for Followspot Joysticks."""

    modified = Signal()

    def __init__(
        self,
        joystick_engine: JoystickEngine,
        parent: QWidget | None = None,
        param_provider: Any = None,
    ) -> None:
        super().__init__(parent)
        self._joy = joystick_engine
        self._param_provider = param_provider
        self._show: Show | None = None
        self._syncing = False
        self._learning = False
        self._profiles: list[dict[str, Any]] = []
        self._user_profile_ids: set[str] = set()
        self._captured_param: tuple[str, str, int] | None = None
        self._last_glow_state: dict[int, str] = {}

        root = QVBoxLayout(self)
        root.setContentsMargins(6, 6, 6, 6)
        root.setSpacing(6)

        if not self._joy.pygame_available:
            warn = QLabel("pygame-ce not installed: physical USB/BT controller polling unavailable (Web Remote touch & browser gamepads still work).")
            warn.setWordWrap(True)
            warn.setStyleSheet("color: #F59E0B; font-size: 11px;")
            root.addWidget(warn)

        # Slot management header
        slot_row = QHBoxLayout()
        slot_row.setSpacing(4)
        slot_row.addWidget(QLabel("Spot:"))
        self.slot_combo = QComboBox()
        self.slot_combo.setToolTip("Select Followspot Joystick slot (add multiple slots for multiple operators)")
        slot_row.addWidget(self.slot_combo, 1)
        self.add_slot_btn = QPushButton("+ Spot")
        self.add_slot_btn.setToolTip("Add another Followspot Joystick slot")
        self.del_slot_btn = QPushButton("- Del")
        self.del_slot_btn.setToolTip("Remove the selected Joystick slot")
        self.slot_enable_chk = QCheckBox("Enabled")
        self.slot_enable_chk.setChecked(True)
        self.override_btn = QPushButton("OVERRIDE")
        self.override_btn.setCheckable(True)
        self.override_btn.setToolTip(
            "Lock manual Joystick Override ON regardless of cue arm/disarm state (cannot be overridden by Disarm cues)"
        )
        slot_row.addWidget(self.add_slot_btn)
        slot_row.addWidget(self.del_slot_btn)
        slot_row.addWidget(self.slot_enable_chk)
        slot_row.addWidget(self.override_btn)
        root.addLayout(slot_row)

        # Profile library bar
        prof_row = QHBoxLayout()
        prof_row.setSpacing(4)
        prof_row.addWidget(QLabel("Profile:"))
        self.profile_combo = QComboBox()
        self.profile_combo.setToolTip("Joystick mapping & calibration profile")
        prof_row.addWidget(self.profile_combo, 1)
        self.save_prof_btn = QPushButton("Save As…")
        self.del_prof_btn = QPushButton("Del")
        self.del_prof_btn.setStyleSheet(
            "QPushButton:disabled { color: #55635A; background-color: #131814; border: 1px solid #222B24; }"
        )
        self.autolink_btn = QPushButton("Auto-Link")
        self.autolink_btn.setToolTip("Auto-link moving-head fixtures and Joystick profiles")
        prof_row.addWidget(self.save_prof_btn)
        prof_row.addWidget(self.del_prof_btn)
        prof_row.addWidget(self.autolink_btn)
        root.addLayout(prof_row)

        # Inner sub-tabs for clean space inside left panel
        self.sub_tabs = QTabWidget()
        root.addWidget(self.sub_tabs, 1)

        # --- Sub-tab 1: Setup & Calibration ---
        cal_scroll = QScrollArea()
        cal_scroll.setWidgetResizable(True)
        cal_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        cal_w = QWidget()
        cal_l = QVBoxLayout(cal_w)
        cal_l.setContentsMargins(4, 4, 6, 4)
        cal_l.setSpacing(5)

        dev_form = QFormLayout()
        dev_form.setSpacing(4)
        dev_form.setHorizontalSpacing(6)
        dev_form.setFieldGrowthPolicy(QFormLayout.ExpandingFieldsGrow)
        dev_row = QHBoxLayout()
        dev_row.setSpacing(4)
        self.device_combo = QComboBox()
        self.device_combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.device_combo.setMinimumContentsLength(6)
        self.device_combo.setMinimumWidth(0)
        self.device_combo.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.refresh_dev_btn = QPushButton("↻")
        self.refresh_dev_btn.setFixedWidth(33)
        self.refresh_dev_btn.setToolTip("Rescan attached USB/Bluetooth game controllers")
        dev_row.addWidget(self.device_combo, 1)
        dev_row.addWidget(self.refresh_dev_btn)
        dev_form.addRow("Controller:", dev_row)

        self.target_combo = QComboBox()
        self.target_combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.target_combo.setMinimumContentsLength(6)
        self.target_combo.setMinimumWidth(0)
        self.target_combo.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.target_combo.setToolTip("Pin this Joystick slot to a specific Fixture or Fixture Group")
        dev_form.addRow("Pinned Target:", self.target_combo)

        mode_row = QHBoxLayout()
        mode_row.setSpacing(4)
        self.mode_combo = QComboBox()
        self.mode_combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.mode_combo.setMinimumContentsLength(6)
        self.mode_combo.setMinimumWidth(0)
        self.mode_combo.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.mode_combo.addItem("Relative (Velocity)", "relative")
        self.mode_combo.addItem("Absolute (Stage)", "absolute")
        self.park_btn = QPushButton("Park")
        self.park_btn.setCheckable(True)
        self.park_btn.setStyleSheet("padding: 2px 6px;")
        self.home_btn = QPushButton("Home")
        self.home_btn.setStyleSheet("padding: 2px 6px;")
        mode_row.addWidget(self.mode_combo, 1)
        mode_row.addWidget(self.park_btn)
        mode_row.addWidget(self.home_btn)
        dev_form.addRow("Control Mode:", mode_row)
        cal_l.addLayout(dev_form)

        # Visualizer + Calibration Sliders side-by-side
        vis_row = QHBoxLayout()
        vis_row.setSpacing(6)
        vis_col = QVBoxLayout()
        self.stick_vis = _StickVisualizerWidget()
        self.live_readout_lbl = QLabel("Idle\nPan 32768 / Tilt 16384")
        self.live_readout_lbl.setAlignment(Qt.AlignCenter)
        self.live_readout_lbl.setStyleSheet("font-size: 10px; color: #9BB0A3;")
        self.cal_zero_btn = QPushButton("Calibrate Zero")
        self.cal_zero_btn.setToolTip("Sample current resting stick offset and adjust deadzone to remove drift")
        vis_col.addWidget(self.stick_vis, 0, Qt.AlignHCenter)
        vis_col.addWidget(self.live_readout_lbl)
        vis_col.addWidget(self.cal_zero_btn)
        vis_col.addStretch(1)

        sl_form = QFormLayout()
        sl_form.setSpacing(4)
        sl_form.setHorizontalSpacing(6)

        self.speed_slider = QSlider(Qt.Horizontal)
        self.speed_slider.setRange(5, 150)
        self.speed_slider.setMinimumWidth(60)
        self.speed_val_lbl = QLabel("35%/s")
        self.speed_val_lbl.setFixedWidth(40)
        sp_row = QHBoxLayout()
        sp_row.setSpacing(4)
        sp_row.addWidget(self.speed_slider, 1)
        sp_row.addWidget(self.speed_val_lbl)
        sl_form.addRow("Travel Speed:", sp_row)

        self.ease_slider = QSlider(Qt.Horizontal)
        self.ease_slider.setRange(15, 95)  # Always non-zero so ease-in/out is mandatory
        self.ease_slider.setMinimumWidth(60)
        self.ease_val_lbl = QLabel("65%")
        self.ease_val_lbl.setFixedWidth(40)
        ez_row = QHBoxLayout()
        ez_row.setSpacing(4)
        ez_row.addWidget(self.ease_slider, 1)
        ez_row.addWidget(self.ease_val_lbl)
        sl_form.addRow("Ease In/Out:", ez_row)

        self.deadzone_slider = QSlider(Qt.Horizontal)
        self.deadzone_slider.setRange(2, 35)
        self.deadzone_slider.setMinimumWidth(60)
        self.dz_val_lbl = QLabel("10%")
        self.dz_val_lbl.setFixedWidth(40)
        dz_row = QHBoxLayout()
        dz_row.setSpacing(4)
        dz_row.addWidget(self.deadzone_slider, 1)
        dz_row.addWidget(self.dz_val_lbl)
        sl_form.addRow("Deadzone:", dz_row)

        self.curve_slider = QSlider(Qt.Horizontal)
        self.curve_slider.setRange(10, 35)  # / 10 -> 1.0 .. 3.5
        self.curve_slider.setMinimumWidth(60)
        self.curve_val_lbl = QLabel("2.2")
        self.curve_val_lbl.setFixedWidth(40)
        cv_row = QHBoxLayout()
        cv_row.setSpacing(4)
        cv_row.addWidget(self.curve_slider, 1)
        cv_row.addWidget(self.curve_val_lbl)
        sl_form.addRow("Curve:", cv_row)

        ax_row = QHBoxLayout()
        ax_row.setSpacing(4)
        self.pan_axis_spin = QSpinBox()
        self.pan_axis_spin.setRange(0, 15)
        self.pan_axis_spin.setFixedWidth(68)
        self.tilt_axis_spin = QSpinBox()
        self.tilt_axis_spin.setRange(0, 15)
        self.tilt_axis_spin.setFixedWidth(68)
        self.inv_pan_chk = QCheckBox("Inv H")
        self.inv_tilt_chk = QCheckBox("Inv V")
        ax_row.addWidget(QLabel("Pan:"))
        ax_row.addWidget(self.pan_axis_spin)
        ax_row.addWidget(QLabel("Tilt:"))
        ax_row.addWidget(self.tilt_axis_spin)
        ax_row.addWidget(self.inv_pan_chk)
        ax_row.addWidget(self.inv_tilt_chk)
        ax_row.addStretch(1)
        sl_form.addRow("Axes:", ax_row)

        trig_row = QHBoxLayout()
        trig_row.setSpacing(4)
        self.trig_dim_combo = QComboBox()
        self.trig_dim_combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.trig_dim_combo.setMinimumContentsLength(6)
        self.trig_dim_combo.setMinimumWidth(0)
        self.trig_dim_combo.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.trig_dim_combo.addItem("None (Cue Controls Dimmer)", -1)
        for ax_i in range(8):
            lbl = f"Axis {ax_i}"
            if ax_i == 4:
                lbl = "Axis 4 (LT / L2)"
            elif ax_i == 5:
                lbl = "Axis 5 (RT / R2)"
            self.trig_dim_combo.addItem(lbl, ax_i)
        self.trig_inv_chk = QCheckBox("Inv")
        trig_row.addWidget(self.trig_dim_combo, 1)
        trig_row.addWidget(self.trig_inv_chk)
        sl_form.addRow("Trig Dim:", trig_row)

        vis_row.addLayout(vis_col)
        vis_row.addLayout(sl_form, 1)
        cal_l.addLayout(vis_row)

        # Soft Stage Bounds
        bounds_box = QGroupBox("Soft Pan / Tilt Limits (16-bit)")
        b_form = QFormLayout(bounds_box)
        b_form.setSpacing(4)
        pan_b_row = QHBoxLayout()
        self.pan_min_spin = QSpinBox()
        self.pan_min_spin.setRange(0, 65535)
        self.pan_max_spin = QSpinBox()
        self.pan_max_spin.setRange(0, 65535)
        self.pan_max_spin.setValue(65535)
        self.pan_set_min_btn = QPushButton("Set Min")
        self.pan_set_max_btn = QPushButton("Set Max")
        pan_b_row.addWidget(self.pan_min_spin)
        pan_b_row.addWidget(self.pan_max_spin)
        pan_b_row.addWidget(self.pan_set_min_btn)
        pan_b_row.addWidget(self.pan_set_max_btn)
        b_form.addRow("Pan:", pan_b_row)

        tilt_b_row = QHBoxLayout()
        self.tilt_min_spin = QSpinBox()
        self.tilt_min_spin.setRange(0, 65535)
        self.tilt_max_spin = QSpinBox()
        self.tilt_max_spin.setRange(0, 65535)
        self.tilt_max_spin.setValue(65535)
        self.tilt_set_min_btn = QPushButton("Set Min")
        self.tilt_set_max_btn = QPushButton("Set Max")
        self.reset_bounds_btn = QPushButton("Full")
        tilt_b_row.addWidget(self.tilt_min_spin)
        tilt_b_row.addWidget(self.tilt_max_spin)
        tilt_b_row.addWidget(self.tilt_set_min_btn)
        tilt_b_row.addWidget(self.tilt_set_max_btn)
        tilt_b_row.addWidget(self.reset_bounds_btn)
        b_form.addRow("Tilt:", tilt_b_row)
        cal_l.addWidget(bounds_box)
        cal_l.addStretch(1)

        cal_scroll.setWidget(cal_w)
        self.sub_tabs.addTab(cal_scroll, "Setup & Calibration")

        # --- Sub-tab 2: Button & Trigger Mappings ---
        map_w = QWidget()
        map_l = QVBoxLayout(map_w)
        map_l.setContentsMargins(6, 6, 6, 6)
        map_l.setSpacing(6)

        map_btn_row = QHBoxLayout()
        self.learn_btn = QPushButton("Learn Input")
        self.learn_btn.setCheckable(True)
        self.learn_btn.setToolTip("Click then press any button, trigger, stick axis, or D-Pad on the controller")
        self.add_map_btn = QPushButton("+ Add Mapping")
        self.del_map_btn = QPushButton("- Remove")
        map_btn_row.addWidget(self.learn_btn)
        map_btn_row.addWidget(self.add_map_btn)
        map_btn_row.addWidget(self.del_map_btn)
        map_btn_row.addStretch(1)
        map_l.addLayout(map_btn_row)

        self.capture_hint_lbl = QLabel(
            "Tip: Click any label in Dimmer, Color & Effects to assign its parameter & value to the selected row."
        )
        self.capture_hint_lbl.setWordWrap(True)
        self.capture_hint_lbl.setStyleSheet("color: #8EA395; font-size: 11px;")
        map_l.addWidget(self.capture_hint_lbl)

        self.map_table = QTableWidget(0, 7)
        self.map_table.setHorizontalHeaderLabels(["Input", "Parameter", "Mode", "Value", "Press", "Time", "Color"])
        hdr = self.map_table.horizontalHeader()
        hdr.setMinimumSectionSize(38)
        hdr.setSectionResizeMode(0, QHeaderView.Fixed)
        hdr.setSectionResizeMode(1, QHeaderView.Stretch)
        hdr.setSectionResizeMode(2, QHeaderView.Fixed)
        hdr.setSectionResizeMode(3, QHeaderView.Fixed)
        hdr.setSectionResizeMode(4, QHeaderView.Fixed)
        hdr.setSectionResizeMode(5, QHeaderView.Fixed)
        hdr.setSectionResizeMode(6, QHeaderView.Fixed)
        self.map_table.setColumnWidth(0, 52)
        self.map_table.setColumnWidth(2, 52)
        self.map_table.setColumnWidth(3, 50)
        self.map_table.setColumnWidth(4, 60)
        self.map_table.setColumnWidth(5, 54)
        self.map_table.setColumnWidth(6, 42)
        self.map_table.verticalHeader().setVisible(False)
        self.map_table.setSelectionBehavior(QTableWidget.SelectRows)
        map_l.addWidget(self.map_table, 1)
        self.sub_tabs.addTab(map_w, "Button Mappings")

        # --- Sub-tab 3: Colors, Gobos & Hot Strobe ---
        fx_scroll = QScrollArea()
        fx_scroll.setWidgetResizable(True)
        fx_w = QWidget()
        fx_l = QVBoxLayout(fx_w)
        fx_l.setContentsMargins(6, 6, 6, 6)
        fx_l.setSpacing(6)

        # Hot Strobe box
        hs_box = QGroupBox("Hot Strobe Trigger")
        hs_form = QFormLayout(hs_box)
        hs_form.setSpacing(4)
        hs_row1 = QHBoxLayout()
        self.hs_role_combo = QComboBox()
        self.hs_role_combo.addItems(["strobe", "shutter", "raw"])
        self.hs_rate_spin = QSpinBox()
        self.hs_rate_spin.setRange(0, 255)
        self.hs_open_spin = QSpinBox()
        self.hs_open_spin.setRange(0, 255)
        self.hs_mode_combo = QComboBox()
        self.hs_mode_combo.addItem("Hold (Momentary Flash)", "hold")
        self.hs_mode_combo.addItem("Toggle On/Off", "toggle")
        hs_row1.addWidget(QLabel("Ch:"))
        hs_row1.addWidget(self.hs_role_combo)
        hs_row1.addWidget(QLabel("Rate:"))
        hs_row1.addWidget(self.hs_rate_spin)
        hs_row1.addWidget(QLabel("Rest:"))
        hs_row1.addWidget(self.hs_open_spin)
        hs_row1.addWidget(self.hs_mode_combo, 1)
        hs_form.addRow("Strobe:", hs_row1)

        hs_row2 = QHBoxLayout()
        self.hs_use_dim_chk = QCheckBox("Force Dimmer:")
        self.hs_dim_spin = QSpinBox()
        self.hs_dim_spin.setRange(0, 255)
        self.hs_use_col_chk = QCheckBox("Flash Color:")
        self.hs_col_btn = QPushButton("Color")
        self.hs_col_btn.setFixedWidth(64)
        hs_row2.addWidget(self.hs_use_dim_chk)
        hs_row2.addWidget(self.hs_dim_spin)
        hs_row2.addWidget(self.hs_use_col_chk)
        hs_row2.addWidget(self.hs_col_btn)
        hs_row2.addStretch(1)
        hs_form.addRow("Intensity:", hs_row2)
        fx_l.addWidget(hs_box)

        # Color Palette Steps
        col_box = QGroupBox("Color Steps (Direct # & Next/Prev)")
        col_l = QVBoxLayout(col_box)
        col_btn_row = QHBoxLayout()
        self.add_col_btn = QPushButton("+ Add Color Step")
        self.del_col_btn = QPushButton("- Remove")
        self.test_col_btn = QPushButton("Apply Selected")
        col_btn_row.addWidget(self.add_col_btn)
        col_btn_row.addWidget(self.del_col_btn)
        col_btn_row.addWidget(self.test_col_btn)
        col_btn_row.addStretch(1)
        col_l.addLayout(col_btn_row)
        self.color_table = QTableWidget(0, 4)
        self.color_table.setHorizontalHeaderLabels(["#", "Label", "Type", "RGB / Ch:Val"])
        self.color_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeToContents)
        self.color_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        self.color_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeToContents)
        self.color_table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeToContents)
        self.color_table.verticalHeader().setVisible(False)
        self.color_table.setMinimumHeight(115)
        col_l.addWidget(self.color_table)
        fx_l.addWidget(col_box)

        # Gobo / Beam Steps
        gobo_box = QGroupBox("Gobo / Beam Range Steps (Direct # & Next/Prev)")
        gobo_l = QVBoxLayout(gobo_box)
        gobo_btn_row = QHBoxLayout()
        self.add_gobo_btn = QPushButton("+ Add Gobo Step")
        self.del_gobo_btn = QPushButton("- Remove")
        self.test_gobo_btn = QPushButton("Apply Selected")
        gobo_btn_row.addWidget(self.add_gobo_btn)
        gobo_btn_row.addWidget(self.del_gobo_btn)
        gobo_btn_row.addWidget(self.test_gobo_btn)
        gobo_btn_row.addStretch(1)
        gobo_l.addLayout(gobo_btn_row)
        self.gobo_table = QTableWidget(0, 4)
        self.gobo_table.setHorizontalHeaderLabels(["#", "Label", "Channel Role", "DMX (0-255)"])
        self.gobo_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeToContents)
        self.gobo_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        self.gobo_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeToContents)
        self.gobo_table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeToContents)
        self.gobo_table.verticalHeader().setVisible(False)
        self.gobo_table.setMinimumHeight(115)
        gobo_l.addWidget(self.gobo_table)
        fx_l.addWidget(gobo_box)

        fx_scroll.setWidget(fx_w)
        self.sub_tabs.addTab(fx_scroll, "Colors, Gobos & Strobe")

        # Wire UI events
        self.slot_combo.currentIndexChanged.connect(self._on_slot_selected)
        self.add_slot_btn.clicked.connect(self._add_slot)
        self.del_slot_btn.clicked.connect(self._remove_slot)
        self.slot_enable_chk.toggled.connect(self._on_controls_changed)
        self.override_btn.toggled.connect(self._on_override_toggled)

        self.profile_combo.currentIndexChanged.connect(lambda _i: self._on_profile_combo_changed())
        self.save_prof_btn.clicked.connect(self._save_profile_as)
        self.del_prof_btn.clicked.connect(self._delete_selected_profile)
        self.autolink_btn.clicked.connect(self._auto_link_slots)

        self.refresh_dev_btn.clicked.connect(self._refresh_devices)
        self.device_combo.currentIndexChanged.connect(self._on_controls_changed)
        self.target_combo.currentIndexChanged.connect(self._on_controls_changed)
        self.mode_combo.currentIndexChanged.connect(self._on_controls_changed)
        self.park_btn.toggled.connect(self._on_park_toggled)
        self.home_btn.clicked.connect(self._on_home_clicked)
        self.cal_zero_btn.clicked.connect(self._on_calibrate_zero)

        for sl in (self.speed_slider, self.ease_slider, self.deadzone_slider, self.curve_slider):
            sl.valueChanged.connect(self._on_controls_changed)
        self.pan_axis_spin.valueChanged.connect(self._on_controls_changed)
        self.tilt_axis_spin.valueChanged.connect(self._on_controls_changed)
        self.inv_pan_chk.toggled.connect(self._on_controls_changed)
        self.inv_tilt_chk.toggled.connect(self._on_controls_changed)
        self.trig_dim_combo.currentIndexChanged.connect(self._on_controls_changed)
        self.trig_inv_chk.toggled.connect(self._on_controls_changed)

        self.pan_min_spin.valueChanged.connect(self._on_controls_changed)
        self.pan_max_spin.valueChanged.connect(self._on_controls_changed)
        self.tilt_min_spin.valueChanged.connect(self._on_controls_changed)
        self.tilt_max_spin.valueChanged.connect(self._on_controls_changed)
        self.pan_set_min_btn.clicked.connect(lambda: self._capture_bound("pan_min"))
        self.pan_set_max_btn.clicked.connect(lambda: self._capture_bound("pan_max"))
        self.tilt_set_min_btn.clicked.connect(lambda: self._capture_bound("tilt_min"))
        self.tilt_set_max_btn.clicked.connect(lambda: self._capture_bound("tilt_max"))
        self.reset_bounds_btn.clicked.connect(self._reset_bounds)

        self.learn_btn.toggled.connect(self._on_learn_toggled)
        self.add_map_btn.clicked.connect(self._add_mapping_row)
        self.del_map_btn.clicked.connect(self._remove_mapping_row)

        self.hs_role_combo.currentTextChanged.connect(self._on_hot_strobe_changed)
        self.hs_rate_spin.valueChanged.connect(self._on_hot_strobe_changed)
        self.hs_open_spin.valueChanged.connect(self._on_hot_strobe_changed)
        self.hs_mode_combo.currentIndexChanged.connect(self._on_hot_strobe_changed)
        self.hs_use_dim_chk.toggled.connect(self._on_hot_strobe_changed)
        self.hs_dim_spin.valueChanged.connect(self._on_hot_strobe_changed)
        self.hs_use_col_chk.toggled.connect(self._on_hot_strobe_changed)
        self.hs_col_btn.clicked.connect(self._pick_hot_strobe_color)

        self.add_col_btn.clicked.connect(self._add_color_step)
        self.del_col_btn.clicked.connect(self._remove_color_step)
        self.test_col_btn.clicked.connect(self._apply_selected_color_step)
        self.add_gobo_btn.clicked.connect(self._add_gobo_step)
        self.del_gobo_btn.clicked.connect(self._remove_gobo_step)
        self.test_gobo_btn.clicked.connect(self._apply_selected_gobo_step)

        self._vis_timer = QTimer(self)
        self._vis_timer.setInterval(50)
        self._vis_timer.timeout.connect(self._update_live_monitor)
        self._vis_timer.start()

        self._refresh_profile_combo()

    def bind_show(self, show: Show) -> None:
        self._show = show
        self.refresh()

    def refresh(self) -> None:
        self._refresh_slot_combo()
        self._refresh_devices(rescan=False)
        self._refresh_target_combo()
        self._sync_slot_to_ui()

    def _current_slot(self) -> dict[str, Any] | None:
        if self._show is None:
            return None
        sid = self.slot_combo.currentData()
        for s in self._show.joystick_slots or []:
            if isinstance(s, dict) and str(s.get("id")) == str(sid):
                return s
        return None

    def _refresh_slot_combo(self) -> None:
        prev = self.slot_combo.currentData()
        self._syncing = True
        try:
            self.slot_combo.clear()
            if self._show is not None:
                for s in self._show.joystick_slots or []:
                    if isinstance(s, dict) and s.get("id"):
                        self.slot_combo.addItem(str(s.get("name") or s["id"]), str(s["id"]))
            if prev:
                idx = self.slot_combo.findData(prev)
                if idx >= 0:
                    self.slot_combo.setCurrentIndex(idx)
        finally:
            self._syncing = False

    def _refresh_profile_combo(self, select_id: str | None = None) -> None:
        self._profiles = load_joystick_profiles()
        self._user_profile_ids = user_joystick_profile_ids()
        self.profile_combo.blockSignals(True)
        self.profile_combo.clear()
        for p in self._profiles:
            self.profile_combo.addItem(str(p.get("name") or p.get("id")), str(p.get("id")))
        if select_id:
            idx = self.profile_combo.findData(select_id)
            if idx >= 0:
                self.profile_combo.setCurrentIndex(idx)
        self.profile_combo.blockSignals(False)
        self._update_profile_buttons_state()

    def _update_profile_buttons_state(self) -> None:
        sel_pid = str(self.profile_combo.currentData() or "")
        self.del_prof_btn.setEnabled(bool(sel_pid and sel_pid in self._user_profile_ids))

    def _on_profile_combo_changed(self) -> None:
        if self._syncing:
            self._update_profile_buttons_state()
            return
        slot = self._current_slot()
        if slot is None:
            self._update_profile_buttons_state()
            return
        sel_pid = str(self.profile_combo.currentData() or "")
        cur_pid = str(slot.get("profile_id") or "")
        if sel_pid and sel_pid != cur_pid:
            self._apply_selected_profile()
        else:
            self._update_profile_buttons_state()

    def _refresh_devices(self, rescan: bool = True) -> None:
        devs = self._joy.refresh_devices() if rescan else self._joy.get_devices()
        slot = self._current_slot()
        cur_dev = str(slot.get("device_id", "")) if slot else ""
        self.device_combo.blockSignals(True)
        self.device_combo.clear()
        self.device_combo.addItem("Unassigned (None)", "")
        self.device_combo.addItem("Web Remote Only", "web_remote")
        for d in devs:
            self.device_combo.addItem(f"[{d.index}] {d.name}", d.device_id)
        if cur_dev and self.device_combo.findData(cur_dev) < 0:
            self.device_combo.addItem(f"(Saved) {cur_dev.split('#', 1)[0]}", cur_dev)
        idx = self.device_combo.findData(cur_dev)
        self.device_combo.setCurrentIndex(max(0, idx))
        self.device_combo.blockSignals(False)

    def _refresh_target_combo(self) -> None:
        slot = self._current_slot()
        self.target_combo.blockSignals(True)
        self.target_combo.clear()
        self.target_combo.addItem("(Unassigned)", ("none", None))
        if self._show is not None:
            for grp in self._show.fixture_groups:
                self.target_combo.addItem(
                    f"Group: {grp.name} ({len(grp.channel_nums)} fx)",
                    ("group", grp.id),
                )
            for fx in sorted(self._show.patch, key=lambda f: f.channel_num):
                self.target_combo.addItem(
                    f"Ch {fx.channel_num}: {fx.label}",
                    ("channel", int(fx.channel_num)),
                )
        if slot is not None:
            gid = slot.get("target_group_id")
            ch = slot.get("target_channel_num")
            key = ("group", gid) if gid else (("channel", int(ch)) if ch is not None else ("none", None))
            for i in range(self.target_combo.count()):
                if self.target_combo.itemData(i) == key:
                    self.target_combo.setCurrentIndex(i)
                    break
        self.target_combo.blockSignals(False)

    def _on_slot_selected(self) -> None:
        if not self._syncing:
            self._sync_slot_to_ui()

    def _sync_slot_to_ui(self) -> None:
        slot = self._current_slot()
        has_slot = slot is not None
        self.sub_tabs.setEnabled(has_slot)
        self.slot_enable_chk.setEnabled(has_slot)
        self.override_btn.setEnabled(has_slot)
        self.del_slot_btn.setEnabled(has_slot)
        if slot is None:
            self.override_btn.blockSignals(True)
            self.override_btn.setChecked(False)
            self.override_btn.setStyleSheet("")
            self.override_btn.blockSignals(False)
            self._update_profile_buttons_state()
            return

        rt = self._joy.runtime_for(str(slot["id"]))
        self._syncing = True
        try:
            self.slot_enable_chk.setChecked(bool(slot.get("enabled", True)))
            self.override_btn.setChecked(bool(rt.manual_override))
            self._style_override_btn(rt.manual_override)
            self.park_btn.setChecked(bool(rt.parked))

            pid = str(slot.get("profile_id") or "")
            p_idx = self.profile_combo.findData(pid)
            if p_idx >= 0:
                self.profile_combo.setCurrentIndex(p_idx)

            d_idx = self.device_combo.findData(str(slot.get("device_id") or ""))
            self.device_combo.setCurrentIndex(max(0, d_idx))
            self._refresh_target_combo()

            m_idx = self.mode_combo.findData(str(slot.get("control_mode") or "relative"))
            self.mode_combo.setCurrentIndex(max(0, m_idx))

            sp = int(round(float(slot.get("travel_speed_pct", 35.0))))
            self.speed_slider.setValue(max(5, min(150, sp)))
            self.speed_val_lbl.setText(f"{self.speed_slider.value()}%/s")

            ez = int(round(float(slot.get("smoothness", 0.65)) * 100))
            self.ease_slider.setValue(max(15, min(95, ez)))
            self.ease_val_lbl.setText(f"{self.ease_slider.value()}%")

            dz = int(round(float(slot.get("deadzone", 0.10)) * 100))
            self.deadzone_slider.setValue(max(2, min(35, dz)))
            self.dz_val_lbl.setText(f"{self.deadzone_slider.value()}%")

            cv = int(round(float(slot.get("response_curve", 2.2)) * 10))
            self.curve_slider.setValue(max(10, min(35, cv)))
            self.curve_val_lbl.setText(f"{self.curve_slider.value() / 10.0:.1f}")

            self.pan_axis_spin.setValue(int(slot["pan_axis"]) if slot.get("pan_axis") is not None else 0)
            self.tilt_axis_spin.setValue(int(slot["tilt_axis"]) if slot.get("tilt_axis") is not None else 1)
            self.inv_pan_chk.setChecked(bool(slot.get("invert_pan", False)))
            self.inv_tilt_chk.setChecked(bool(slot.get("invert_tilt", False)))

            t_ax = slot.get("trigger_dimmer_axis")
            t_idx = self.trig_dim_combo.findData(-1 if t_ax is None else int(t_ax))
            self.trig_dim_combo.setCurrentIndex(max(0, t_idx))
            self.trig_inv_chk.setChecked(bool(slot.get("trigger_dimmer_invert", False)))

            self.pan_min_spin.setValue(int(slot["pan_min"]) if slot.get("pan_min") is not None else 0)
            self.pan_max_spin.setValue(int(slot["pan_max"]) if slot.get("pan_max") is not None else 65535)
            self.tilt_min_spin.setValue(int(slot["tilt_min"]) if slot.get("tilt_min") is not None else 0)
            self.tilt_max_spin.setValue(int(slot["tilt_max"]) if slot.get("tilt_max") is not None else 65535)

            hs = slot.get("hot_strobe") or default_hot_strobe()
            self.hs_role_combo.setCurrentText(str(hs.get("channel_role") or "strobe"))
            self.hs_rate_spin.setValue(int(hs.get("strobe_value", 210)))
            self.hs_open_spin.setValue(int(hs.get("open_value", 0)))
            hs_m_idx = self.hs_mode_combo.findData(str(hs.get("mode", "hold")))
            self.hs_mode_combo.setCurrentIndex(max(0, hs_m_idx))
            self.hs_use_dim_chk.setChecked(bool(hs.get("use_dimmer", True)))
            self.hs_dim_spin.setValue(int(hs.get("dimmer_value", 255)))
            self.hs_use_col_chk.setChecked(bool(hs.get("use_color", False)))
            fc = hs.get("flash_color") or [255, 255, 255]
            self.hs_col_btn.setStyleSheet(
                f"background-color: rgb({int(fc[0])},{int(fc[1])},{int(fc[2])}); color: #111; font-weight: 700;"
            )

            self._rebuild_mappings_table(slot)
            self._rebuild_color_table(slot)
            self._rebuild_gobo_table(slot)
        finally:
            self._syncing = False
        self._update_profile_buttons_state()

    def _style_override_btn(self, active: bool) -> None:
        if active:
            self.override_btn.setStyleSheet(
                "QPushButton { background-color: #D97706; color: #111111; border: 1px solid #FBBF24; "
                "border-radius: 4px; padding: 4px 8px; font-weight: 700; }"
            )
        else:
            self.override_btn.setStyleSheet(
                "QPushButton { background-color: #1D251F; color: #C2CEC6; border: 1px solid #2E3A32; "
                "border-radius: 4px; padding: 4px 8px; font-weight: 600; }"
            )

    def _assign_free_controller(self, slot: dict[str, Any]) -> None:
        """Assign the first unused controller; disable if all attached controllers are already taken."""
        if self._show is None:
            return
        used_dev_ids = {
            str(s.get("device_id") or "").strip()
            for s in self._show.joystick_slots
            if isinstance(s, dict) and s.get("enabled", True) and str(s.get("device_id") or "").strip()
        }
        devs = self._joy.get_devices()
        for d in devs:
            if d.device_id in used_dev_ids:
                continue
            slot["device_id"] = d.device_id
            slot["enabled"] = True
            return
        # No free controller available: leave unassigned & disabled instead of hijacking another slot
        slot["device_id"] = ""
        if self._show.joystick_slots and any(isinstance(s, dict) and s.get("enabled", True) for s in self._show.joystick_slots):
            slot["enabled"] = False

    def _add_slot(self) -> None:
        if self._show is None:
            return
        idx = len(self._show.joystick_slots) + 1
        existing_ids = {str(s.get("id")) for s in self._show.joystick_slots}
        while f"spot-{idx}" in existing_ids:
            idx += 1
        prof = next((p for p in self._profiles if p.get("id") == self.profile_combo.currentData()), None)
        slot = default_joystick_slot(slot_index=idx, profile=prof)
        # Auto-pick first unpinned moving head if available
        used_ch = {s.get("target_channel_num") for s in self._show.joystick_slots if s.get("target_channel_num") is not None}
        for fx in self._show.patch:
            if fx.channel_num not in used_ch and self._is_moving_fixture(fx):
                slot["target_channel_num"] = fx.channel_num
                break
        self._assign_free_controller(slot)
        self._show.joystick_slots.append(slot)
        self._joy.configure_from_show(self._show)
        self._refresh_slot_combo()
        self.slot_combo.setCurrentIndex(self.slot_combo.count() - 1)
        self._sync_slot_to_ui()
        self.modified.emit()

    def _remove_slot(self) -> None:
        slot = self._current_slot()
        if slot is None or self._show is None:
            return
        sid = str(slot["id"])
        self._joy.set_manual_override(sid, False)
        self._show.joystick_slots = [s for s in self._show.joystick_slots if str(s.get("id")) != sid]
        self._joy.configure_from_show(self._show)
        self._refresh_slot_combo()
        self._sync_slot_to_ui()
        self.modified.emit()

    def _is_moving_fixture(self, fx: PatchedFixture) -> bool:
        if self._joy._artnet is None:
            return False
        prof = self._joy._artnet.profiles.get(fx.profile_id)
        if not prof:
            return False
        roles = {str(c.get("role", "")) for c in prof.get("channels", [])}
        return "pan_coarse" in roles or "tilt_coarse" in roles

    def _auto_link_slots(self) -> None:
        """Auto-link moving-head fixtures and matching Joystick Profiles."""
        if self._show is None:
            return
        movers = [fx for fx in self._show.patch if self._is_moving_fixture(fx)]
        if not movers:
            QMessageBox.information(self, "Auto-Link", "No moving-head fixtures (with Pan/Tilt) are patched yet.")
            return
        used = {s.get("target_channel_num") for s in self._show.joystick_slots if s.get("target_channel_num") is not None}
        added = 0
        for fx in movers:
            if fx.channel_num in used:
                continue
            prof = next(
                (p for p in self._profiles if fx.profile_id in (p.get("auto_link_profile_ids") or [])),
                None,
            )
            idx = len(self._show.joystick_slots) + 1
            slot = default_joystick_slot(slot_index=idx, profile=prof)
            slot["name"] = f"Spot: {fx.label}"
            slot["target_channel_num"] = fx.channel_num
            self._assign_free_controller(slot)
            self._show.joystick_slots.append(slot)
            added += 1
        self._joy.configure_from_show(self._show)
        self._refresh_slot_combo()
        if added > 0:
            self.slot_combo.setCurrentIndex(self.slot_combo.count() - 1)
            self._sync_slot_to_ui()
            self.modified.emit()
        QMessageBox.information(
            self,
            "Auto-Link",
            f"Linked {added} moving fixture(s) to Joystick followspot slots." if added else "All moving fixtures are already linked.",
        )

    def _on_override_toggled(self, checked: bool) -> None:
        if self._syncing:
            return
        slot = self._current_slot()
        if slot is None:
            return
        self._joy.set_manual_override(str(slot["id"]), checked)
        self._style_override_btn(checked)

    def _on_park_toggled(self, checked: bool) -> None:
        if self._syncing:
            return
        slot = self._current_slot()
        if slot is not None:
            self._joy.runtime_for(str(slot["id"])).parked = bool(checked)

    def _on_home_clicked(self) -> None:
        slot = self._current_slot()
        if slot is not None:
            self._joy.trigger_slot_action(str(slot["id"]), "home")

    def _on_calibrate_zero(self) -> None:
        slot = self._current_slot()
        if slot is None:
            return
        res = self._joy.calibrate_rest_zero(str(slot["id"]))
        if res is not None:
            self._sync_slot_to_ui()
            self.modified.emit()

    def _on_controls_changed(self) -> None:
        if self._syncing:
            return
        slot = self._current_slot()
        if slot is None:
            return
        slot["enabled"] = bool(self.slot_enable_chk.isChecked())
        slot["device_id"] = str(self.device_combo.currentData() or "")
        kind, val = self.target_combo.currentData() or ("none", None)
        if kind == "group":
            slot["target_group_id"] = val
            slot["target_channel_num"] = None
        elif kind == "channel":
            slot["target_group_id"] = None
            slot["target_channel_num"] = int(val)
        else:
            slot["target_group_id"] = None
            slot["target_channel_num"] = None
        slot["control_mode"] = str(self.mode_combo.currentData() or "relative")
        slot["travel_speed_pct"] = float(self.speed_slider.value())
        slot["smoothness"] = max(0.15, float(self.ease_slider.value()) / 100.0)
        slot["deadzone"] = float(self.deadzone_slider.value()) / 100.0
        slot["response_curve"] = float(self.curve_slider.value()) / 10.0
        slot["pan_axis"] = int(self.pan_axis_spin.value())
        slot["tilt_axis"] = int(self.tilt_axis_spin.value())
        slot["invert_pan"] = bool(self.inv_pan_chk.isChecked())
        slot["invert_tilt"] = bool(self.inv_tilt_chk.isChecked())
        td_data = self.trig_dim_combo.currentData()
        slot["trigger_dimmer_axis"] = None if td_data is None or int(td_data) < 0 else int(td_data)
        slot["trigger_dimmer_invert"] = bool(self.trig_inv_chk.isChecked())
        slot["pan_min"] = int(self.pan_min_spin.value())
        slot["pan_max"] = max(int(self.pan_min_spin.value()), int(self.pan_max_spin.value()))
        slot["tilt_min"] = int(self.tilt_min_spin.value())
        slot["tilt_max"] = max(int(self.tilt_min_spin.value()), int(self.tilt_max_spin.value()))

        self.speed_val_lbl.setText(f"{self.speed_slider.value()}%/s")
        self.ease_val_lbl.setText(f"{self.ease_slider.value()}%")
        self.dz_val_lbl.setText(f"{self.deadzone_slider.value()}%")
        self.curve_val_lbl.setText(f"{self.curve_slider.value() / 10.0:.1f}")
        self._joy._sync_slot_activation()
        self.modified.emit()

    def _capture_bound(self, key: str) -> None:
        slot = self._current_slot()
        if slot is None:
            return
        rt = self._joy.runtime_for(str(slot["id"]))
        val = int(round(rt.pan_f)) if key.startswith("pan") else int(round(rt.tilt_f))
        slot[key] = max(0, min(65535, val))
        self._sync_slot_to_ui()
        self.modified.emit()

    def _reset_bounds(self) -> None:
        slot = self._current_slot()
        if slot is None:
            return
        slot["pan_min"], slot["pan_max"] = 0, 65535
        slot["tilt_min"], slot["tilt_max"] = 0, 65535
        self._sync_slot_to_ui()
        self.modified.emit()

    def _apply_selected_profile(self) -> None:
        slot = self._current_slot()
        if slot is None:
            return
        pid = self.profile_combo.currentData()
        prof = next((p for p in self._profiles if p.get("id") == pid), None)
        if prof is not None:
            apply_profile_to_slot(slot, prof)
            self._joy._sync_slot_activation()
            self._sync_slot_to_ui()
            self.modified.emit()

    def _save_profile_as(self) -> None:
        slot = self._current_slot()
        if slot is None:
            return
        name, ok = QInputDialog.getText(self, "Save Joystick Profile", "Profile name:", text=f"{slot.get('name', 'Followspot')} Profile")
        if not ok or not name.strip():
            return
        prof = {
            "id": "",
            "name": name.strip(),
            "auto_link_profile_ids": list(slot.get("auto_link_profile_ids") or []),
            "control_mode": slot.get("control_mode", "relative"),
            "pan_axis": slot.get("pan_axis", 0),
            "tilt_axis": slot.get("tilt_axis", 1),
            "trigger_dimmer_axis": slot.get("trigger_dimmer_axis"),
            "trigger_dimmer_invert": slot.get("trigger_dimmer_invert", False),
            "invert_pan": slot.get("invert_pan", False),
            "invert_tilt": slot.get("invert_tilt", False),
            "deadzone": slot.get("deadzone", 0.10),
            "travel_speed_pct": slot.get("travel_speed_pct", 35.0),
            "fine_multiplier": slot.get("fine_multiplier", 0.25),
            "boost_multiplier": slot.get("boost_multiplier", 2.0),
            "response_curve": slot.get("response_curve", 2.2),
            "smoothness": slot.get("smoothness", 0.65),
            "hot_strobe": copy.deepcopy(slot.get("hot_strobe") or default_hot_strobe()),
            "color_steps": copy.deepcopy(slot.get("color_steps") or default_color_steps()),
            "gobo_steps": copy.deepcopy(slot.get("gobo_steps") or default_gobo_steps()),
            "mappings": copy.deepcopy(slot.get("mappings") or []),
        }
        # Optionally auto-link to pinned fixture's profile
        if slot.get("target_channel_num") is not None and self._show is not None:
            fx = next((f for f in self._show.patch if f.channel_num == slot["target_channel_num"]), None)
            if fx and fx.profile_id not in prof["auto_link_profile_ids"]:
                prof["auto_link_profile_ids"].append(fx.profile_id)
        saved = save_user_joystick_profile(prof)
        slot["profile_id"] = saved["id"]
        self._refresh_profile_combo(select_id=saved["id"])
        self.modified.emit()

    def _delete_selected_profile(self) -> None:
        pid = str(self.profile_combo.currentData() or "")
        if not pid:
            return
        if not delete_user_joystick_profile(pid):
            QMessageBox.information(self, "Delete Profile", "Bundled default profiles cannot be deleted (only custom saved profiles).")
            return
        self._refresh_profile_combo()

    def _refresh_target_parameters(self) -> None:
        slot = self._current_slot()
        if slot is not None:
            was_syncing = self._syncing
            self._syncing = True
            try:
                self._rebuild_mappings_table(slot)
            finally:
                self._syncing = was_syncing

    def capture_parameter(self, param_key: str, label: str, value: int) -> None:
        """Load clicked Lighting parameter & current value into the active/new mapping row."""
        val_i = max(0, min(255, int(value)))
        self._captured_param = (param_key, label, val_i)
        self.capture_hint_lbl.setStyleSheet("color: #50C878; font-size: 11px; font-weight: 600;")
        self.capture_hint_lbl.setText(f"Extracted: {label} = {val_i}")
        slot = self._current_slot()
        if slot is None or not self.isVisible():
            return
        mappings = slot.setdefault("mappings", [])
        row = self.map_table.currentRow()
        if not (0 <= row < len(mappings)):
            # Switch to Button Mappings and add a new row ready to bind
            code = "btn:0"
            mappings.append(
                {
                    "input_type": "button",
                    "input_code": code,
                    "input_label": self._joy.friendly_input_label(code),
                    "action": "param",
                    "param_key": param_key,
                    "param_label": label,
                    "mode": "value",
                    "value": val_i,
                }
            )
            row = len(mappings) - 1
        else:
            m = mappings[row]
            code = str(m.get("input_code") or "")
            is_axis = code.startswith("axis:") and not code.endswith("+")
            m["action"] = "param"
            m["param_key"] = param_key
            m["param_label"] = label
            m["mode"] = m.get("mode") if m.get("mode") in ("value", "slider") else ("slider" if is_axis else "value")
            m["value"] = val_i
        self._syncing = True
        self._rebuild_mappings_table(slot)
        self.map_table.selectRow(row)
        self._syncing = False
        self.sub_tabs.setCurrentIndex(1)
        self.modified.emit()

    def capture_color_preset(self, r: int, g: int, b: int) -> None:
        """Add or update a Joystick Button Mapping row with a favorite RGB color value."""
        r_c, g_c, b_c = max(0, min(255, int(r))), max(0, min(255, int(g))), max(0, min(255, int(b)))
        hex_c = f"#{r_c:02x}{g_c:02x}{b_c:02x}"
        param_key = f"color:rgb:{r_c},{g_c},{b_c}"
        label = f"Color {hex_c}"
        self._captured_param = (param_key, label, 0)
        self.capture_hint_lbl.setStyleSheet("color: #50C878; font-size: 11px; font-weight: 600;")
        self.capture_hint_lbl.setText(f"Extracted: {label} (RGB {r_c},{g_c},{b_c})")
        slot = self._current_slot()
        if slot is None:
            return
        mappings = slot.setdefault("mappings", [])
        row = self.map_table.currentRow()
        if not (0 <= row < len(mappings)):
            code = "btn:0"
            mappings.append(
                {
                    "input_type": "button",
                    "input_code": code,
                    "input_label": self._joy.friendly_input_label(code),
                    "action": "param",
                    "param_key": param_key,
                    "param_label": label,
                    "mode": "value",
                    "value": 0,
                }
            )
            row = len(mappings) - 1
        else:
            m = mappings[row]
            m["action"] = "param"
            m["param_key"] = param_key
            m["param_label"] = label
            m["mode"] = "value"
            m["value"] = 0
        self._syncing = True
        self._rebuild_mappings_table(slot)
        self.map_table.selectRow(row)
        self._syncing = False
        self.sub_tabs.setCurrentIndex(1)
        self.modified.emit()

    def _slot_dmx_params(self, slot: dict[str, Any]) -> list[tuple[str, str, int]]:
        ch = slot.get("target_channel_num")
        if ch is None and self._show is not None and slot.get("target_group_id"):
            grp = next((g for g in self._show.fixture_groups if g.id == slot["target_group_id"]), None)
            if grp and grp.channel_nums:
                ch = grp.channel_nums[0]
        if self._param_provider is not None:
            return list(self._param_provider(ch))
        return [("dimmer", "Dimmer", 255)]

    @staticmethod
    def _is_web_remote_slot(slot: dict[str, Any]) -> bool:
        if str(slot.get("profile_id") or "").strip() == "web_remote_followspot":
            return True
        if str(slot.get("device_id") or "").strip() == WEB_REMOTE_DEVICE_ID:
            return True
        for m in slot.get("mappings") or []:
            if isinstance(m, dict) and str(m.get("input_code") or "").startswith("web:"):
                return True
        return False

    def _style_map_color_btn(self, btn: QPushButton, hex_color: str) -> None:
        hx = (hex_color or "").strip()
        btn.setProperty("color_hex", hx)
        if hx and QColor(hx).isValid():
            btn.setStyleSheet(
                f"QPushButton {{ background-color: {hx}; border: 1px solid #99a3ad; border-radius: 3px; }}"
                f"QPushButton:hover {{ border: 1px solid #ffffff; }}"
            )
            btn.setToolTip(f"Button color: {hx} (Click to change, right-click to clear)")
        else:
            btn.setStyleSheet(
                "QPushButton { background-color: #252c37; border: 1px dashed #5d6978; border-radius: 3px; }"
                "QPushButton:hover { border: 1px solid #50C878; }"
            )
            btn.setToolTip("Click to pick button color (right-click to clear)")

    def _set_color_picker_cell(self, row: int, m: dict[str, Any]) -> None:
        wrap = QWidget()
        hl = QHBoxLayout(wrap)
        hl.setContentsMargins(2, 2, 2, 2)
        hl.setAlignment(Qt.AlignCenter)
        btn = QPushButton("")
        btn.setFixedSize(26, 20)
        btn.setCursor(Qt.PointingHandCursor)
        btn.setContextMenuPolicy(Qt.CustomContextMenu)
        self._style_map_color_btn(btn, str(m.get("color") or ""))
        btn.clicked.connect(lambda _chk=False, r=row, b=btn: self._pick_mapping_color(r, b))
        btn.customContextMenuRequested.connect(lambda _pos, r=row, b=btn: self._clear_mapping_color(r, b))
        hl.addWidget(btn)
        self.map_table.setCellWidget(row, 6, wrap)

    def _pick_mapping_color(self, row: int, btn: QPushButton) -> None:
        slot = self._current_slot()
        if slot is None:
            return
        cur_hex = str(btn.property("color_hex") or "").strip()
        initial = QColor(cur_hex) if cur_hex and QColor(cur_hex).isValid() else QColor("#3b82f6")
        col = QColorDialog.getColor(initial, self, f"Button {row + 1} Color")
        if col.isValid():
            self._style_map_color_btn(btn, col.name())
            self._save_mappings_from_table(row)

    def _clear_mapping_color(self, row: int, btn: QPushButton) -> None:
        slot = self._current_slot()
        if slot is None:
            return
        self._style_map_color_btn(btn, "")
        self._save_mappings_from_table(row)

    def _rebuild_mappings_table(self, slot: dict[str, Any]) -> None:
        self._last_glow_state.clear()
        mappings = slot.get("mappings") or []
        dmx_params = self._slot_dmx_params(slot)
        is_web = self._is_web_remote_slot(slot)
        max_web_n = max(8, len(mappings))
        if is_web:
            for m_item in mappings:
                if isinstance(m_item, dict):
                    c_str = str(m_item.get("input_code") or "")
                    if c_str.startswith("web:"):
                        try:
                            max_web_n = max(max_web_n, int(c_str.split(":", 1)[1].strip()))
                        except ValueError:
                            pass
        self.map_table.setColumnWidth(0, 52 if is_web else 118)
        self.map_table.setRowCount(len(mappings))
        for r, m in enumerate(mappings):
            in_combo = QComboBox()
            in_combo.setMinimumWidth(0)
            in_combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
            in_combo.setEditable(True)
            if is_web:
                for n in range(1, max_web_n + 1):
                    in_combo.addItem(str(n), f"web:{n}")
                cur_code = str(m.get("input_code") or "")
                idx = in_combo.findData(cur_code)
                if idx >= 0:
                    in_combo.setCurrentIndex(idx)
                elif cur_code:
                    lbl_txt = cur_code.split(":", 1)[1] if cur_code.startswith("web:") else cur_code
                    in_combo.addItem(lbl_txt, cur_code)
                    in_combo.setCurrentIndex(in_combo.count() - 1)
                else:
                    in_combo.setEditText("")
            else:
                for code, lbl in COMMON_INPUT_CODES:
                    in_combo.addItem(lbl, code)
                cur_code = str(m.get("input_code") or "")
                idx = in_combo.findData(cur_code)
                if idx >= 0:
                    in_combo.setCurrentIndex(idx)
                else:
                    in_combo.setEditText(cur_code)
            in_combo.currentIndexChanged.connect(lambda _i, row=r: self._save_mappings_from_table(row))
            in_combo.editTextChanged.connect(lambda _t, row=r: self._save_mappings_from_table(row))
            self.map_table.setCellWidget(r, 0, in_combo)

            target_combo = QComboBox()
            target_combo = QComboBox()
            target_combo.setMinimumWidth(0)
            target_combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
            target_combo.addItem("— None —", ("none", "", ""))
            for pk, plbl, _pv in dmx_params:
                target_combo.addItem(f"DMX: {plbl}", ("param", pk, plbl))
            cur_action = str(m.get("action") or "")
            cur_pk = str(m.get("param_key") or "")
            if cur_action == "param" and cur_pk and not any(pk == cur_pk for pk, _l, _v in dmx_params):
                plbl = str(m.get("param_label") or cur_pk)
                target_combo.addItem(f"DMX: {plbl}", ("param", cur_pk, plbl))
            for u_id, u_lbl in UTILITY_TARGETS:
                target_combo.addItem(u_lbl, ("util", u_id, ""))
            if cur_action and cur_action not in ("param", "none") and not any(u_id == cur_action for u_id, _l in UTILITY_TARGETS):
                target_combo.addItem(f"★ {cur_action}", ("util", cur_action, str(m.get("param", ""))))

            matched_i = 0
            if cur_action and cur_action != "none":
                for i in range(1, target_combo.count()):
                    kind, key_or_act, _lbl = target_combo.itemData(i)
                    if cur_action == "param" and kind == "param" and key_or_act == cur_pk:
                        matched_i = i
                        break
                    if cur_action != "param" and kind == "util" and key_or_act == cur_action:
                        matched_i = i
                        break
            target_combo.setCurrentIndex(matched_i)
            target_combo.currentIndexChanged.connect(lambda _i, row=r: self._on_mapping_target_changed(row))
            self.map_table.setCellWidget(r, 1, target_combo)

            is_param = (target_combo.currentData() or ("util",))[0] == "param"
            is_rgb_preset = is_param and str((target_combo.currentData() or ("", ""))[1]).startswith("color:rgb:")
            if is_rgb_preset:
                pk_rgb = str(target_combo.currentData()[1])
                parts = pk_rgb.split(":", 2)[2].split(",")
                r_c, g_c, b_c = (max(0, min(255, int(p))) for p in parts[:3]) if len(parts) >= 3 else (255, 255, 255)
                hex_c = f"#{r_c:02x}{g_c:02x}{b_c:02x}"
                mode_lbl = QLabel("Value")
                mode_lbl.setAlignment(Qt.AlignCenter)
                mode_lbl.setStyleSheet("color: #DCE8FF; font-size: 11px; font-weight: 600;")
                self.map_table.setCellWidget(r, 2, mode_lbl)

                swatch = QLabel(hex_c)
                swatch.setAlignment(Qt.AlignCenter)
                txt_col = "#111111" if QColor(r_c, g_c, b_c).lightness() > 140 else "#FFFFFF"
                swatch.setStyleSheet(
                    f"background-color: {hex_c}; color: {txt_col}; border: 1px solid #555; "
                    "border-radius: 3px; padding: 2px 6px; font-size: 11px; font-weight: 700;"
                )
                self.map_table.setCellWidget(r, 3, swatch)
                self._set_press_and_time_cells(r, m)
            elif is_param:
                mode_str = str(m.get("mode") or "value").lower()
                is_slider = mode_str == "slider"
                mode_btn = QPushButton("Slider" if is_slider else "Value")
                mode_btn.setCheckable(True)
                mode_btn.setChecked(is_slider)
                mode_btn.setToolTip("Value: triggers fixed DMX value | Slider: rides live slider or controller axis")
                mode_btn.setStyleSheet(
                    "QPushButton { background-color: #1D2E3F; color: #DCE8FF; border: 1px solid #4C6EA8; "
                    "border-radius: 4px; padding: 2px 4px; font-size: 11px; font-weight: 600; }"
                    "QPushButton:checked { background-color: #1E5631; color: #D7F5DF; border-color: #50C878; }"
                )
                mode_btn.toggled.connect(lambda chk, row=r, b=mode_btn: self._on_mode_btn_toggled(row, chk, b))
                self.map_table.setCellWidget(r, 2, mode_btn)

                if is_slider:
                    is_ax = cur_code.startswith("axis:") and not cur_code.endswith("+")
                    lbl_w = QLabel("Ride Axis" if is_ax else "Live Slider")
                    lbl_w.setAlignment(Qt.AlignCenter)
                    lbl_w.setStyleSheet("color: #7FB896; font-size: 11px;")
                    self.map_table.setCellWidget(r, 3, lbl_w)
                    self._set_dash_press_and_time_cells(r)
                else:
                    val_sp = QSpinBox()
                    val_sp.setButtonSymbols(QSpinBox.NoButtons)
                    val_sp.setAlignment(Qt.AlignCenter)
                    val_sp.setRange(0, 255)
                    val_sp.setValue(max(0, min(255, int(m.get("value", 255) or 0))))
                    val_sp.valueChanged.connect(lambda _v, row=r: self._save_mappings_from_table(row))
                    self.map_table.setCellWidget(r, 3, val_sp)
                    self._set_press_and_time_cells(r, m)
            else:
                dash_m = QLabel("—")
                dash_m.setAlignment(Qt.AlignCenter)
                dash_m.setStyleSheet("color: #5E6A63;")
                self.map_table.setCellWidget(r, 2, dash_m)

                legacy_param = str(m.get("param", ""))
                if cur_action in ("color_set", "gobo_set", "channel_set", "channel_hold") or legacy_param:
                    par_e = QLineEdit(legacy_param)
                    par_e.setPlaceholderText("step #")
                    par_e.editingFinished.connect(lambda row=r: self._save_mappings_from_table(row))
                    self.map_table.setCellWidget(r, 3, par_e)
                else:
                    dash_v = QLabel("—")
                    dash_v.setAlignment(Qt.AlignCenter)
                    dash_v.setStyleSheet("color: #5E6A63;")
                    self.map_table.setCellWidget(r, 3, dash_v)
                self._set_dash_press_and_time_cells(r)
            self._set_color_picker_cell(r, m)

    def _style_press_mode_btn(self, btn: QPushButton, press_mode: str) -> None:
        pm = press_mode if press_mode in ("trigger", "toggle", "hold") else "toggle"
        btn.setProperty("press_mode", pm)
        if pm == "toggle":
            btn.setText("Toggle")
            btn.setStyleSheet(
                "QPushButton { background-color: #1C3B3A; color: #B8F2E6; border: 1px solid #3FA796; "
                "border-radius: 4px; padding: 2px 4px; font-size: 11px; font-weight: 600; }"
            )
        elif pm == "hold":
            btn.setText("Hold")
            btn.setStyleSheet(
                "QPushButton { background-color: #4E3416; color: #FFE3B3; border: 1px solid #E09F3E; "
                "border-radius: 4px; padding: 2px 4px; font-size: 11px; font-weight: 600; }"
            )
        else:
            btn.setText("Trigger")
            btn.setStyleSheet(
                "QPushButton { background-color: #2A2538; color: #E2DCF5; border: 1px solid #6E5B9A; "
                "border-radius: 4px; padding: 2px 4px; font-size: 11px; font-weight: 600; }"
            )

    def _set_press_and_time_cells(self, row: int, m: dict[str, Any]) -> None:
        press_mode = str(m.get("press_mode") or "toggle").lower()
        press_btn = QPushButton()
        press_btn.setToolTip(
            "Click to cycle — Trigger: sets value once | Toggle: press again to restore previous/cue value | Hold: active only while held"
        )
        self._style_press_mode_btn(press_btn, press_mode)
        press_btn.clicked.connect(lambda _chk=False, r=row, b=press_btn: self._on_press_mode_cycled(r, b))
        self.map_table.setCellWidget(row, 4, press_btn)

        time_sp = QDoubleSpinBox()
        time_sp.setButtonSymbols(QDoubleSpinBox.NoButtons)
        time_sp.setAlignment(Qt.AlignCenter)
        time_sp.setRange(0.0, 30.0)
        time_sp.setSingleStep(0.1)
        time_sp.setDecimals(2)
        time_sp.setSuffix(" s")
        time_sp.setToolTip("Fade duration in seconds (0.00 s = snap immediately)")
        time_sp.setValue(max(0.0, min(30.0, float(m.get("fade_ms", 0) or 0) / 1000.0)))
        time_sp.valueChanged.connect(lambda _v, r=row: self._save_mappings_from_table(r))
        self.map_table.setCellWidget(row, 5, time_sp)

    def _set_dash_press_and_time_cells(self, row: int) -> None:
        for col in (4, 5):
            dash = QLabel("—")
            dash.setAlignment(Qt.AlignCenter)
            dash.setStyleSheet("color: #5E6A63;")
            self.map_table.setCellWidget(row, col, dash)

    def _on_press_mode_cycled(self, row: int, btn: QPushButton) -> None:
        if self._syncing:
            return
        cur = str(btn.property("press_mode") or "toggle").lower()
        nxt = {"toggle": "hold", "hold": "trigger", "trigger": "toggle"}.get(cur, "toggle")
        self._style_press_mode_btn(btn, nxt)
        self._save_mappings_from_table(row)

    def _on_mapping_target_changed(self, row: int) -> None:
        if self._syncing:
            return
        self._save_mappings_from_table(row)
        slot = self._current_slot()
        if slot is not None:
            self._syncing = True
            self._rebuild_mappings_table(slot)
            self.map_table.selectRow(row)
            self._syncing = False

    def _on_mode_btn_toggled(self, row: int, checked: bool, btn: QPushButton) -> None:
        if self._syncing:
            return
        btn.setText("Slider" if checked else "Value")
        self._save_mappings_from_table(row)
        slot = self._current_slot()
        if slot is not None:
            self._syncing = True
            self._rebuild_mappings_table(slot)
            self.map_table.selectRow(row)
            self._syncing = False

    def _save_mappings_from_table(self, _row: int = -1) -> None:
        if self._syncing:
            return
        slot = self._current_slot()
        if slot is None:
            return
        prev_mappings = slot.get("mappings") or []
        dmx_defaults = {pk: pv for pk, _lbl, pv in self._slot_dmx_params(slot)}
        out: list[dict[str, Any]] = []
        for r in range(self.map_table.rowCount()):
            in_c = self.map_table.cellWidget(r, 0)
            tgt_c = self.map_table.cellWidget(r, 1)
            mode_w = self.map_table.cellWidget(r, 2)
            val_w = self.map_table.cellWidget(r, 3)
            press_w = self.map_table.cellWidget(r, 4)
            time_w = self.map_table.cellWidget(r, 5)
            color_w = self.map_table.cellWidget(r, 6)
            if not isinstance(in_c, QComboBox) or not isinstance(tgt_c, QComboBox):
                continue
            prev_m = prev_mappings[r] if r < len(prev_mappings) and isinstance(prev_mappings[r], dict) else {}
            color_hex = str(prev_m.get("color") or "")
            if isinstance(color_w, QWidget):
                c_btn = color_w.findChild(QPushButton)
                if c_btn is not None:
                    color_hex = str(c_btn.property("color_hex") or "")
            txt = in_c.currentText().strip()
            if in_c.currentIndex() >= 0 and txt == in_c.itemText(in_c.currentIndex()) and in_c.currentData():
                code = str(in_c.currentData())
            elif self._is_web_remote_slot(slot) and txt.isdigit():
                code = f"web:{txt}"
            else:
                code = txt
            itype = (
                "hat"
                if code.startswith("hat:")
                else ("axis_btn" if code.endswith("+") else ("axis" if code.startswith("axis:") else "button"))
            )
            tgt_data = tgt_c.currentData() or ("none", "", "")
            kind, key_or_act, plbl = tgt_data
            if kind == "none":
                out.append(
                    {
                        "input_type": itype,
                        "input_code": code,
                        "input_label": self._joy.friendly_input_label(code),
                        "action": "",
                        "param": "",
                        "color": color_hex,
                    }
                )
            elif kind == "param":
                if isinstance(mode_w, QPushButton):
                    mode = "slider" if mode_w.isChecked() else "value"
                else:
                    mode = "slider" if itype == "axis" else str(prev_m.get("mode") or "value")
                is_dim_or_color = key_or_act == "dimmer" or (
                    key_or_act.startswith("color:") and not key_or_act.startswith("color:rgb:")
                )
                if prev_m.get("param_key") != key_or_act and is_dim_or_color:
                    val_i = 255
                elif isinstance(val_w, QSpinBox):
                    val_i = val_w.value()
                elif prev_m.get("param_key") == key_or_act and prev_m.get("value") is not None:
                    val_i = int(prev_m.get("value", 0))
                else:
                    val_i = int(dmx_defaults.get(key_or_act, 255))
                press_mode = (
                    str(press_w.property("press_mode") or "toggle")
                    if isinstance(press_w, QPushButton)
                    else str(prev_m.get("press_mode") or "toggle")
                )
                fade_ms = (
                    int(round(time_w.value() * 1000.0))
                    if isinstance(time_w, QDoubleSpinBox)
                    else int(prev_m.get("fade_ms", 0) or 0)
                )
                out.append(
                    {
                        "input_type": itype,
                        "input_code": code,
                        "input_label": self._joy.friendly_input_label(code),
                        "action": "param",
                        "param_key": key_or_act,
                        "param_label": plbl,
                        "mode": mode,
                        "value": val_i,
                        "press_mode": press_mode,
                        "fade_ms": fade_ms,
                        "color": color_hex,
                    }
                )
            else:
                par_txt = val_w.text().strip() if isinstance(val_w, QLineEdit) else str(plbl or "")
                out.append(
                    {
                        "input_type": itype,
                        "input_code": code,
                        "input_label": self._joy.friendly_input_label(code),
                        "action": str(key_or_act),
                        "param": par_txt,
                        "color": color_hex,
                    }
                )
        slot["mappings"] = out
        self.modified.emit()

    def _on_learn_toggled(self, checked: bool) -> None:
        if not checked:
            self._learning = False
            self.learn_btn.setText("Learn Input")
            self._joy.start_learn(None)
            return
        if not self._joy.refresh_devices():
            self.learn_btn.setChecked(False)
            QMessageBox.information(self, "Learn Input", "No USB/Bluetooth game controller detected.")
            return
        self._learning = True
        self.learn_btn.setText("Press Input…")

        def _captured(itype: str, code: str, label: str) -> None:
            self._learning = False
            self.learn_btn.blockSignals(True)
            self.learn_btn.setChecked(False)
            self.learn_btn.setText("Learn Input")
            self.learn_btn.blockSignals(False)
            slot = self._current_slot()
            if slot is None:
                return
            row = self.map_table.currentRow()
            mappings = list(slot.get("mappings") or [])
            if 0 <= row < len(mappings):
                mappings[row]["input_type"] = itype
                mappings[row]["input_code"] = code
                mappings[row]["input_label"] = label
                if itype == "axis" and mappings[row].get("action") == "param":
                    mappings[row]["mode"] = "slider"
            else:
                mappings.append(
                    {
                        "input_type": itype,
                        "input_code": code,
                        "input_label": label,
                        "action": "",
                        "param": "",
                    }
                )
            slot["mappings"] = mappings
            self._syncing = True
            self._rebuild_mappings_table(slot)
            self._syncing = False
            self.modified.emit()

        self._joy.start_learn(_captured)

    def _add_mapping_row(self) -> None:
        slot = self._current_slot()
        if slot is None:
            return
        if self._is_web_remote_slot(slot):
            used_nums: set[int] = set()
            for m_item in slot.get("mappings") or []:
                if isinstance(m_item, dict):
                    c_str = str(m_item.get("input_code") or "")
                    if c_str.startswith("web:"):
                        try:
                            used_nums.add(int(c_str.split(":", 1)[1].strip()))
                        except ValueError:
                            pass
            next_num = max(used_nums, default=0) + 1
            new_row = {
                "input_type": "button",
                "input_code": f"web:{next_num}",
                "input_label": str(next_num),
                "action": "",
                "param": "",
                "color": "",
            }
        else:
            new_row = {
                "input_type": "button",
                "input_code": "btn:0",
                "input_label": self._joy.friendly_input_label("btn:0"),
                "action": "",
                "param": "",
                "color": "",
            }
        slot.setdefault("mappings", []).append(new_row)
        self._syncing = True
        self._rebuild_mappings_table(slot)
        self.map_table.selectRow(self.map_table.rowCount() - 1)
        self._syncing = False
        self.modified.emit()

    def _remove_mapping_row(self) -> None:
        slot = self._current_slot()
        if slot is None:
            return
        r = self.map_table.currentRow()
        mappings = list(slot.get("mappings") or [])
        if 0 <= r < len(mappings):
            mappings.pop(r)
            slot["mappings"] = mappings
            self._syncing = True
            self._rebuild_mappings_table(slot)
            self._syncing = False
            self.modified.emit()

    def _on_hot_strobe_changed(self) -> None:
        if self._syncing:
            return
        slot = self._current_slot()
        if slot is None:
            return
        hs = dict(slot.get("hot_strobe") or default_hot_strobe())
        hs["channel_role"] = self.hs_role_combo.currentText()
        hs["strobe_value"] = self.hs_rate_spin.value()
        hs["open_value"] = self.hs_open_spin.value()
        hs["mode"] = str(self.hs_mode_combo.currentData() or "hold")
        hs["use_dimmer"] = self.hs_use_dim_chk.isChecked()
        hs["dimmer_value"] = self.hs_dim_spin.value()
        hs["use_color"] = self.hs_use_col_chk.isChecked()
        slot["hot_strobe"] = hs
        self.modified.emit()

    def _pick_hot_strobe_color(self) -> None:
        slot = self._current_slot()
        if slot is None:
            return
        hs = dict(slot.get("hot_strobe") or default_hot_strobe())
        fc = hs.get("flash_color") or [255, 255, 255]
        col = QColorDialog.getColor(QColor(int(fc[0]), int(fc[1]), int(fc[2])), self, "Hot Strobe Flash Color")
        if col.isValid():
            hs["flash_color"] = [col.red(), col.green(), col.blue(), 255, 0, 0]
            hs["use_color"] = True
            slot["hot_strobe"] = hs
            self._sync_slot_to_ui()
            self.modified.emit()

    def _rebuild_color_table(self, slot: dict[str, Any]) -> None:
        steps = slot.get("color_steps") or []
        self.color_table.setRowCount(len(steps))
        for r, st in enumerate(steps):
            num_item = QTableWidgetItem(str(r))
            num_item.setFlags(num_item.flags() & ~Qt.ItemIsEditable)
            self.color_table.setItem(r, 0, num_item)

            lbl_edit = QLineEdit(str(st.get("label", f"Color {r + 1}")))
            lbl_edit.editingFinished.connect(self._save_color_table)
            self.color_table.setCellWidget(r, 1, lbl_edit)

            mode_c = QComboBox()
            mode_c.addItem("RGBWAUV", "rgbwauv")
            mode_c.addItem("Channel DMX", "channel")
            mode_c.setCurrentIndex(1 if st.get("mode") == "channel" else 0)
            mode_c.currentIndexChanged.connect(lambda _i, row=r: self._on_color_mode_changed(row))
            self.color_table.setCellWidget(r, 2, mode_c)

            if st.get("mode") == "channel":
                val_edit = QLineEdit(f"{st.get('channel_role', 'color_macro')}:{int(st.get('value', 0))}")
                val_edit.editingFinished.connect(self._save_color_table)
                self.color_table.setCellWidget(r, 3, val_edit)
            else:
                rgb = st.get("rgbwauv") or [255, 255, 255, 0, 0, 0]
                cbtn = QPushButton(f"{int(rgb[0])},{int(rgb[1])},{int(rgb[2])}")
                cbtn.setStyleSheet(
                    f"background-color: rgb({int(rgb[0])},{int(rgb[1])},{int(rgb[2])}); "
                    f"color: {'#111' if QColor(int(rgb[0]), int(rgb[1]), int(rgb[2])).lightness() > 140 else '#fff'};"
                )
                cbtn.clicked.connect(lambda _c=False, row=r: self._pick_step_rgb(row))
                self.color_table.setCellWidget(r, 3, cbtn)

    def _on_color_mode_changed(self, row: int) -> None:
        if self._syncing:
            return
        slot = self._current_slot()
        if slot is None:
            return
        steps = list(slot.get("color_steps") or [])
        mode_c = self.color_table.cellWidget(row, 2)
        if 0 <= row < len(steps) and isinstance(mode_c, QComboBox):
            steps[row]["mode"] = str(mode_c.currentData() or "rgbwauv")
            slot["color_steps"] = steps
            self._syncing = True
            self._rebuild_color_table(slot)
            self._syncing = False
            self.modified.emit()

    def _pick_step_rgb(self, row: int) -> None:
        slot = self._current_slot()
        if slot is None:
            return
        steps = list(slot.get("color_steps") or [])
        if not (0 <= row < len(steps)):
            return
        rgb = steps[row].get("rgbwauv") or [255, 255, 255, 0, 0, 0]
        col = QColorDialog.getColor(QColor(int(rgb[0]), int(rgb[1]), int(rgb[2])), self, "Pick Step Color")
        if col.isValid():
            steps[row]["rgbwauv"] = [col.red(), col.green(), col.blue(), 0, 0, 0]
            slot["color_steps"] = steps
            self._syncing = True
            self._rebuild_color_table(slot)
            self._syncing = False
            self.modified.emit()

    def _save_color_table(self) -> None:
        if self._syncing:
            return
        slot = self._current_slot()
        if slot is None:
            return
        steps = list(slot.get("color_steps") or [])
        for r in range(min(len(steps), self.color_table.rowCount())):
            lbl_w = self.color_table.cellWidget(r, 1)
            if isinstance(lbl_w, QLineEdit):
                steps[r]["label"] = lbl_w.text().strip() or f"Color {r + 1}"
            val_w = self.color_table.cellWidget(r, 3)
            if steps[r].get("mode") == "channel" and isinstance(val_w, QLineEdit):
                txt = val_w.text().strip()
                if ":" in txt:
                    role, vs = txt.split(":", 1)
                    try:
                        steps[r]["channel_role"] = role.strip() or "color_macro"
                        steps[r]["value"] = max(0, min(255, int(vs.strip())))
                    except ValueError:
                        pass
        slot["color_steps"] = steps
        self.modified.emit()

    def _add_color_step(self) -> None:
        slot = self._current_slot()
        if slot is None:
            return
        slot.setdefault("color_steps", []).append(
            {
                "label": f"Color {len(slot.get('color_steps') or []) + 1}",
                "mode": "rgbwauv",
                "rgbwauv": [255, 255, 255, 0, 0, 0],
                "channel_role": "color_macro",
                "value": 0,
            }
        )
        self._syncing = True
        self._rebuild_color_table(slot)
        self._syncing = False
        self.modified.emit()

    def _remove_color_step(self) -> None:
        slot = self._current_slot()
        if slot is None:
            return
        r = self.color_table.currentRow()
        steps = list(slot.get("color_steps") or [])
        if 0 <= r < len(steps):
            steps.pop(r)
            slot["color_steps"] = steps
            self._syncing = True
            self._rebuild_color_table(slot)
            self._syncing = False
            self.modified.emit()

    def _apply_selected_color_step(self) -> None:
        slot = self._current_slot()
        r = self.color_table.currentRow()
        if slot is not None and r >= 0:
            self._joy.trigger_slot_action(str(slot["id"]), "color_set", r)

    def _rebuild_gobo_table(self, slot: dict[str, Any]) -> None:
        steps = slot.get("gobo_steps") or []
        self.gobo_table.setRowCount(len(steps))
        for r, st in enumerate(steps):
            num_item = QTableWidgetItem(str(r))
            num_item.setFlags(num_item.flags() & ~Qt.ItemIsEditable)
            self.gobo_table.setItem(r, 0, num_item)

            lbl_e = QLineEdit(str(st.get("label", f"Gobo {r + 1}")))
            lbl_e.editingFinished.connect(self._save_gobo_table)
            self.gobo_table.setCellWidget(r, 1, lbl_e)

            role_c = QComboBox()
            role_c.addItems(CHANNEL_ROLES)
            role_c.setCurrentText(str(st.get("channel_role") or "gobo"))
            role_c.currentTextChanged.connect(lambda _t: self._save_gobo_table())
            self.gobo_table.setCellWidget(r, 2, role_c)

            val_sp = QSpinBox()
            val_sp.setRange(0, 255)
            val_sp.setValue(int(st.get("value", 0)))
            val_sp.valueChanged.connect(lambda _v: self._save_gobo_table())
            self.gobo_table.setCellWidget(r, 3, val_sp)

    def _save_gobo_table(self) -> None:
        if self._syncing:
            return
        slot = self._current_slot()
        if slot is None:
            return
        out: list[dict[str, Any]] = []
        for r in range(self.gobo_table.rowCount()):
            lbl_w = self.gobo_table.cellWidget(r, 1)
            role_w = self.gobo_table.cellWidget(r, 2)
            val_w = self.gobo_table.cellWidget(r, 3)
            if isinstance(lbl_w, QLineEdit) and isinstance(role_w, QComboBox) and isinstance(val_w, QSpinBox):
                out.append(
                    {
                        "label": lbl_w.text().strip() or f"Gobo {r + 1}",
                        "channel_role": role_w.currentText(),
                        "value": val_w.value(),
                    }
                )
        slot["gobo_steps"] = out
        self.modified.emit()

    def _add_gobo_step(self) -> None:
        slot = self._current_slot()
        if slot is None:
            return
        slot.setdefault("gobo_steps", []).append(
            {"label": f"Gobo {len(slot.get('gobo_steps') or []) + 1}", "channel_role": "gobo", "value": 0}
        )
        self._syncing = True
        self._rebuild_gobo_table(slot)
        self._syncing = False
        self.modified.emit()

    def _remove_gobo_step(self) -> None:
        slot = self._current_slot()
        if slot is None:
            return
        r = self.gobo_table.currentRow()
        steps = list(slot.get("gobo_steps") or [])
        if 0 <= r < len(steps):
            steps.pop(r)
            slot["gobo_steps"] = steps
            self._syncing = True
            self._rebuild_gobo_table(slot)
            self._syncing = False
            self.modified.emit()

    def _apply_selected_gobo_step(self) -> None:
        slot = self._current_slot()
        r = self.gobo_table.currentRow()
        if slot is not None and r >= 0:
            self._joy.trigger_slot_action(str(slot["id"]), "gobo_set", r)

    def _update_live_monitor(self) -> None:
        slot = self._current_slot()
        if slot is None:
            return
        rt = self._joy.runtime_for(str(slot["id"]))
        self.stick_vis.set_state(
            rt.raw_pan,
            rt.raw_tilt,
            rt.shaped_pan,
            rt.shaped_tilt,
            float(slot.get("deadzone", 0.10)),
            rt.active_control,
            rt.manual_override,
        )
        if rt.manual_override:
            st_txt = "OVERRIDE LOCKED"
        elif rt.active_control:
            st_txt = "Cue Armed (Active)"
        else:
            st_txt = "Disarmed (Idle)"
        if rt.hot_strobe_active:
            st_txt += " • STROBE"
        elif rt.parked:
            st_txt += " • PARKED"
        self.live_readout_lbl.setText(f"{st_txt}\nPan {int(round(rt.pan_f))} / Tilt {int(round(rt.tilt_f))}")

        if self.override_btn.isChecked() != rt.manual_override:
            self.override_btn.blockSignals(True)
            self.override_btn.setChecked(rt.manual_override)
            self._style_override_btn(rt.manual_override)
            self.override_btn.blockSignals(False)
        if self.park_btn.isChecked() != rt.parked:
            self.park_btn.blockSignals(True)
            self.park_btn.setChecked(rt.parked)
            self.park_btn.blockSignals(False)
        inv_p = bool(slot.get("invert_pan", False))
        if self.inv_pan_chk.isChecked() != inv_p:
            self.inv_pan_chk.blockSignals(True)
            self.inv_pan_chk.setChecked(inv_p)
            self.inv_pan_chk.blockSignals(False)
        inv_t = bool(slot.get("invert_tilt", False))
        if self.inv_tilt_chk.isChecked() != inv_t:
            self.inv_tilt_chk.blockSignals(True)
            self.inv_tilt_chk.setChecked(inv_t)
            self.inv_tilt_chk.blockSignals(False)

        self._update_mapping_press_glow(rt)

    def _update_mapping_press_glow(self, rt: Any) -> None:
        """Highlight currently pressed button rows in Button Mappings (green = mapped, amber = double-mapped)."""
        if not self.isVisible() or self.sub_tabs.currentIndex() != 1:
            return
        pressed = rt.prev_pressed
        row_codes: list[str] = []
        counts: dict[str, int] = {}
        for r in range(self.map_table.rowCount()):
            in_c = self.map_table.cellWidget(r, 0)
            if isinstance(in_c, QComboBox):
                txt = in_c.currentText().strip()
                if in_c.currentIndex() >= 0 and txt == in_c.itemText(in_c.currentIndex()) and in_c.currentData():
                    code = str(in_c.currentData())
                else:
                    code = txt
            else:
                code = ""
            row_codes.append(code)
            if code:
                counts[code] = counts.get(code, 0) + 1

        for r, code in enumerate(row_codes):
            is_down = bool(code and code in pressed)
            if is_down and counts.get(code, 0) > 1:
                state = "dup"
            elif is_down:
                state = "hit"
            else:
                state = "off"
            if self._last_glow_state.get(r) == state:
                continue
            self._last_glow_state[r] = state
            in_c = self.map_table.cellWidget(r, 0)
            if not isinstance(in_c, QComboBox):
                continue
            if state == "dup":
                in_c.setStyleSheet(
                    "QComboBox { background-color: #4A320C; color: #FFE8A3; "
                    "border: 2px solid #FBBF24; border-radius: 4px; font-weight: 700; }"
                )
            elif state == "hit":
                in_c.setStyleSheet(
                    "QComboBox { background-color: #1B4D2B; color: #E4FFEC; "
                    "border: 2px solid #50C878; border-radius: 4px; font-weight: 700; }"
                )
            else:
                in_c.setStyleSheet("")
