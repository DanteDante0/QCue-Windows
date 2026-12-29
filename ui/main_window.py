"""Primary operator shell: GO/Panic, Cue Table, Active Cues, Audio/Video/Light Inspectors, OSC/MIDI."""

from __future__ import annotations

import copy
import json
from pathlib import Path
import shutil
import sys
from typing import Any
import zipfile

from PySide6.QtCore import QEvent, QSettings, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QColor, QGuiApplication, QKeySequence, QShortcut, QUndoCommand, QUndoStack
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QColorDialog,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QProgressDialog,
    QPushButton,
    QScrollArea,
    QSlider,
    QSpinBox,
    QSplitter,
    QTabBar,
    QTabWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from core.artnet import ArtNetEngine
from core.engine import CueEngine
from core.joystick_engine import JoystickEngine
from core.osc_midi import OscMidiBridge
from core.preflight import run_preflight, summarize_issues
from core.show_model import (
    AudioCue,
    BaseCue,
    ChaseCue,
    CueState,
    DevampCue,
    FadeCue,
    GotoCue,
    GroupCue,
    GroupMode,
    ImageCue,
    LightCue,
    LoadCue,
    MemoCue,
    OscCue,
    Show,
    SpecialLXCue,
    StartCue,
    StopCue,
    TextCue,
    VideoCue,
    WaitCue,
    autosave_path,
    create_default_show,
    cue_from_dict,
    effective_cue_duration_ms,
    load_show,
    make_relative_media_path,
    resolve_media_path,
    save_show,
)
from media.audio_engine import AudioEngine, discover_audio_output_devices
from media.transcoder import (
    RESOLUTION_PRESETS,
    classify_media_extension,
    exceeds_1080p,
    probe_media,
    resize_image_file,
    transcode_to_h264_async,
)
from media.video_gl import StageOutputWindow, VideoStageManager
from media.waveform import extract_peaks_async
from ui.cue_table import CueTableModel, CueTableView, HotkeyEdit
from core.web_remote import WebRemoteServer
from ui.cards_inspector import CardsInspectorWidget
from ui.group_inspector import GroupInspectorWidget
from ui.light_inspector import LightInspectorWidget
from ui.specials_inspector import SpecialsInspectorWidget
from ui.remote_access_inspector import RemoteAccessInspectorWidget
from ui.surface_editor import SurfaceEditorWidget
from ui.slider_utils import make_toggle_button
from ui.waveform_widget import AudioInspectorWidget, format_mm_ss_ms


def _load_recent_shows() -> list[str]:
    settings = QSettings("QCue", "ShowCue")
    raw = settings.value("recent_shows", []) or []
    if isinstance(raw, str):
        raw = [raw]
    out: list[str] = []
    seen: set[str] = set()
    for p in raw:
        sp = str(p).strip()
        if sp:
            pp = Path(sp)
            if pp.exists() and not pp.name.startswith("._"):
                rp = str(pp.resolve())
                if rp not in seen:
                    seen.add(rp)
                    out.append(rp)

    # Autoscan app root folder (and current working directory) for existing .cueshow files
    app_root = Path(__file__).resolve().parent.parent
    scan_dirs = [app_root]
    cwd = Path.cwd()
    if cwd.resolve() != app_root.resolve():
        scan_dirs.append(cwd)
    for d in scan_dirs:
        if not d.exists():
            continue
        for f in sorted(d.glob("*.cueshow"), key=lambda x: x.stat().st_mtime, reverse=True):
            if f.name.startswith("._"):
                continue
            rp = str(f.resolve())
            if rp not in seen:
                seen.add(rp)
                out.append(rp)
    return out


def _remember_recent_show(path: Path) -> None:
    resolved = str(path.resolve())
    items = [p for p in _load_recent_shows() if p != resolved]
    items.insert(0, resolved)
    QSettings("QCue", "ShowCue").setValue("recent_shows", items[:20])


def _remove_recent_show(path_str: str) -> None:
    items = [p for p in _load_recent_shows() if p != path_str]
    QSettings("QCue", "ShowCue").setValue("recent_shows", items)


class SavedShowsDialog(QDialog):
    """Startup & File-menu Saved Shows Manager to open a saved .cueshow or start a new show."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("QCue — Saved Shows Manager")
        self.resize(540, 360)
        self.selected_path: Path | None = None
        self.create_new: bool = False

        layout = QVBoxLayout(self)
        hdr = QLabel("Select a saved show to open, or start a new show:")
        hdr.setStyleSheet("font-weight: 700; color: #50C878;")
        layout.addWidget(hdr)

        self.shows_list = QListWidget()
        self.shows_list.itemDoubleClicked.connect(lambda _it: self._open_selected())
        layout.addWidget(self.shows_list, 1)

        btn_row = QHBoxLayout()
        self.open_btn = QPushButton("Open Selected")
        self.open_btn.setDefault(True)
        self.open_btn.setStyleSheet(
            "QPushButton:enabled { background-color: #3E9E63; color: #000000; border: 1px solid #50C878; font-weight: 700; }"
            "QPushButton:enabled:hover { background-color: #4BB574; }"
            "QPushButton:disabled { color: #55635A; }"
        )
        self.new_btn = QPushButton("New Show")
        self.browse_btn = QPushButton("Browse...")
        self.remove_btn = QPushButton("Remove")
        self.remove_btn.setStyleSheet(
            "QPushButton:enabled { background-color: #3D1212; color: #FCA5A5; border: 1px solid #B91C1C; }"
            "QPushButton:enabled:hover { background-color: #5C1A1A; border-color: #EF4444; }"
            "QPushButton:disabled { color: #55635A; }"
        )
        for b in (self.remove_btn, self.new_btn, self.browse_btn, self.open_btn):
            btn_row.addWidget(b)
        layout.addLayout(btn_row)

        self.open_btn.clicked.connect(self._open_selected)
        self.new_btn.clicked.connect(self._start_new)
        self.browse_btn.clicked.connect(self._browse)
        self.remove_btn.clicked.connect(self._remove_selected)

        self._populate()

    def _populate(self) -> None:
        self.shows_list.clear()
        for sp in _load_recent_shows():
            p = Path(sp)
            item = QListWidgetItem(f"{p.stem}   —   {p}")
            item.setData(Qt.UserRole, sp)
            self.shows_list.addItem(item)
        if self.shows_list.count() > 0:
            self.shows_list.setCurrentRow(0)
        self.open_btn.setEnabled(self.shows_list.count() > 0)
        self.remove_btn.setEnabled(self.shows_list.count() > 0)

    def _open_selected(self) -> None:
        item = self.shows_list.currentItem()
        if item is None:
            return
        p = Path(str(item.data(Qt.UserRole)))
        if p.exists():
            self.selected_path = p
            self.create_new = False
            self.accept()

    def _start_new(self) -> None:
        self.selected_path = None
        self.create_new = True
        self.accept()

    def _browse(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Open ShowCue Project", "", "ShowCue (*.cueshow)")
        if path:
            p = Path(path)
            _remember_recent_show(p)
            self.selected_path = p
            self.create_new = False
            self.accept()

    def _remove_selected(self) -> None:
        item = self.shows_list.currentItem()
        if item is None:
            return
        _remove_recent_show(str(item.data(Qt.UserRole)))
        self._populate()


class EditCueFieldCommand(QUndoCommand):
    """QUndoCommand for reversible single-field cue edits."""

    def __init__(self, model: CueTableModel, show: Show, cue_id: str, field: str, old_val, new_val) -> None:
        super().__init__(f"Edit {field}")
        self._model = model
        self._show = show
        self._cue_id = cue_id
        self._field = field
        self._old = old_val
        self._new = new_val

    def redo(self) -> None:
        cue = self._show.get_cue(self._cue_id)
        if cue is not None:
            setattr(cue, self._field, self._new)
            self._model.refresh_cue(self._cue_id)

    def undo(self) -> None:
        cue = self._show.get_cue(self._cue_id)
        if cue is not None:
            setattr(cue, self._field, self._old)
            self._model.refresh_cue(self._cue_id)


class InsertCueCommand(QUndoCommand):
    """QUndoCommand for adding a cue at an index."""

    def __init__(self, model: CueTableModel, engine: CueEngine, cue: BaseCue, index: int) -> None:
        super().__init__(f"Add cue {cue.number}")
        self._model = model
        self._engine = engine
        self._cue = cue
        self._index = index

    def redo(self) -> None:
        self._engine.show.cues.insert(self._index, self._cue)
        self._model.refresh_all()
        self._engine.set_standby(self._cue.id)

    def undo(self) -> None:
        idx = self._engine.show.cue_index(self._cue.id)
        if idx >= 0:
            self._engine.show.cues.pop(idx)
            self._model.refresh_all()


class DeleteCueCommand(QUndoCommand):
    """QUndoCommand for deleting one or more selected cues (restoring group memberships on undo)."""

    def __init__(self, model: CueTableModel, engine: CueEngine, entries: list[tuple[BaseCue, int, list[str]]]) -> None:
        label = f"Delete cue {entries[0][0].number}" if len(entries) == 1 else f"Delete {len(entries)} cues"
        super().__init__(label)
        self._model = model
        self._engine = engine
        # entries: list of (cue, original_index_in_show_cues, group_ids_containing_cue)
        self._entries = sorted(entries, key=lambda e: e[1])

    def redo(self) -> None:
        ids = {c.id for c, _, _ in self._entries}
        for cid in ids:
            self._engine.show.remove_from_all_groups(cid)
        self._engine.show.cues = [c for c in self._engine.show.cues if c.id not in ids]
        self._model.refresh_all()

    def undo(self) -> None:
        for cue, orig_idx, gids in self._entries:
            self._engine.show.cues.insert(min(orig_idx, len(self._engine.show.cues)), cue)
            for gid in gids:
                grp = self._engine.show.get_cue(gid)
                if isinstance(grp, GroupCue) and cue.id not in grp.children:
                    grp.children.append(cue.id)
        self._model.refresh_all()


class MoveIntoGroupCommand(QUndoCommand):
    """QUndoCommand for moving a cue into an existing GroupCue."""

    def __init__(self, model: CueTableModel, engine: CueEngine, cue_id: str, target_group_id: str) -> None:
        super().__init__("Move cue into group")
        self._model = model
        self._engine = engine
        self._cue_id = cue_id
        self._target_gid = target_group_id
        self._prev_snapshot: list[BaseCue] = []
        self._prev_children: dict[str, list[str]] = {}

    def redo(self) -> None:
        show = self._engine.show
        self._prev_snapshot = list(show.cues)
        self._prev_children = {c.id: list(c.children) for c in show.cues if isinstance(c, GroupCue)}
        cue = show.get_cue(self._cue_id)
        grp = show.get_cue(self._target_gid)
        if cue is None or not isinstance(grp, GroupCue) or cue.id == grp.id:
            return
        show.remove_from_all_groups(cue.id)
        if cue.id not in grp.children:
            grp.children.append(cue.id)
        grp.expanded = True
        # Keep cue right after group children
        remaining = [c for c in show.cues if c.id != cue.id]
        g_idx = next((i for i, c in enumerate(remaining) if c.id == grp.id), -1)
        if g_idx >= 0:
            insert_at = g_idx + 1
            while insert_at < len(remaining) and remaining[insert_at].id in grp.children:
                insert_at += 1
            show.cues = remaining[:insert_at] + [cue] + remaining[insert_at:]
        self._model.refresh_all()

    def undo(self) -> None:
        show = self._engine.show
        if self._prev_snapshot:
            show.cues = list(self._prev_snapshot)
            for c in show.cues:
                if isinstance(c, GroupCue) and c.id in self._prev_children:
                    c.children = list(self._prev_children[c.id])
            self._model.refresh_all()


class GroupCuesCommand(QUndoCommand):
    """QUndoCommand for wrapping selected cues into a GroupCue."""

    def __init__(self, model: CueTableModel, engine: CueEngine, group: GroupCue, child_ids: list[str]) -> None:
        super().__init__(f"Group {len(child_ids)} cues")
        self._model = model
        self._engine = engine
        self._group = group
        self._child_ids = list(child_ids)
        self._prev_snapshot: list[BaseCue] = []
        self._prev_children: dict[str, list[str]] = {}

    def redo(self) -> None:
        show = self._engine.show
        self._prev_snapshot = list(show.cues)
        self._prev_children = {c.id: list(c.children) for c in show.cues if isinstance(c, GroupCue)}
        for cid in self._child_ids:
            show.remove_from_all_groups(cid)
        chosen = [show.get_cue(cid) for cid in self._child_ids]
        chosen = [c for c in chosen if c is not None]
        self._group.children = [c.id for c in chosen]
        if chosen:
            first_idx = min(show.cue_index(c.id) for c in chosen)
            chosen_set = {c.id for c in chosen}
            remaining = [c for c in show.cues if c.id not in chosen_set]
            insert_at = max(0, min(first_idx, len(remaining)))
            show.cues = remaining[:insert_at] + [self._group] + chosen + remaining[insert_at:]
        else:
            show.cues.append(self._group)
        self._model.refresh_all()

    def undo(self) -> None:
        show = self._engine.show
        show.cues = list(self._prev_snapshot)
        for c in show.cues:
            if isinstance(c, GroupCue) and c.id in self._prev_children:
                c.children = list(self._prev_children[c.id])
        self._model.refresh_all()


class UngroupCommand(QUndoCommand):
    """QUndoCommand for dissolving a GroupCue while keeping children at top level."""

    def __init__(self, model: CueTableModel, engine: CueEngine, group_id: str) -> None:
        super().__init__("Ungroup")
        self._model = model
        self._engine = engine
        self._group_id = group_id
        self._group: GroupCue | None = None
        self._orig_idx: int = -1

    def redo(self) -> None:
        show = self._engine.show
        idx = show.cue_index(self._group_id)
        grp = show.get_cue(self._group_id)
        if idx >= 0 and isinstance(grp, GroupCue):
            self._group = grp
            self._orig_idx = idx
            show.cues.pop(idx)
            self._model.refresh_all()

    def undo(self) -> None:
        if self._group is not None and self._orig_idx >= 0:
            self._engine.show.cues.insert(min(self._orig_idx, len(self._engine.show.cues)), self._group)
            self._model.refresh_all()


class ReorderCueCommand(QUndoCommand):
    """QUndoCommand for drag-reordering cues in the Cue Table, including in/out of GroupCues."""

    def __init__(
        self,
        model: CueTableModel,
        engine: CueEngine,
        cue_id: str,
        target_group_id: str | None,
        target_group_pos: int,
        target_show_idx: int,
        table: CueTableView | None = None,
    ) -> None:
        super().__init__("Move cue")
        self._model = model
        self._engine = engine
        self._cue_id = cue_id
        self._target_gid = target_group_id
        self._target_gpos = target_group_pos
        self._target_show_idx = target_show_idx
        self._table = table
        self._prev_snapshot: list[BaseCue] = []
        self._prev_children: dict[str, list[str]] = {}

    def redo(self) -> None:
        show = self._engine.show
        self._prev_snapshot = list(show.cues)
        self._prev_children = {c.id: list(c.children) for c in show.cues if isinstance(c, GroupCue)}
        cue = show.get_cue(self._cue_id)
        if cue is None:
            return

        if self._target_gid is not None:
            grp = show.get_cue(self._target_gid)
            if not isinstance(grp, GroupCue) or grp.id == cue.id:
                return
            # Adjust index if moving within the same group
            insert_pos = self._target_gpos
            if cue.id in grp.children:
                old_pos = grp.children.index(cue.id)
                if old_pos < insert_pos:
                    insert_pos -= 1
            show.remove_from_all_groups(cue.id)
            insert_pos = max(0, min(insert_pos, len(grp.children)))
            grp.children.insert(insert_pos, cue.id)
            grp.expanded = True
            # Keep show.cues ordered cleanly with the group
            remaining = [c for c in show.cues if c.id != cue.id]
            g_idx = next((i for i, c in enumerate(remaining) if c.id == grp.id), -1)
            if g_idx >= 0:
                if insert_pos < len(grp.children) - 1:
                    next_child_id = grp.children[insert_pos + 1]
                    pos_in_rem = next((i for i, c in enumerate(remaining) if c.id == next_child_id), g_idx + 1)
                    show.cues = remaining[:pos_in_rem] + [cue] + remaining[pos_in_rem:]
                else:
                    at = g_idx + 1
                    while at < len(remaining) and remaining[at].id in grp.children:
                        at += 1
                    show.cues = remaining[:at] + [cue] + remaining[at:]
        else:
            # Dropping at top level: remove from any group and place at target_show_idx
            show.remove_from_all_groups(cue.id)
            cues = show.cues
            old_idx = next((i for i, c in enumerate(cues) if c.id == cue.id), -1)
            if old_idx >= 0:
                cues.pop(old_idx)
                dest = self._target_show_idx - (1 if old_idx < self._target_show_idx else 0)
                dest = max(0, min(dest, len(cues)))
                cues.insert(dest, cue)

        self._model.refresh_all()
        if self._table is not None:
            row = self._model.row_for_cue(cue.id)
            if row >= 0:
                self._table.selectRow(row)

    def undo(self) -> None:
        show = self._engine.show
        if self._prev_snapshot:
            show.cues = list(self._prev_snapshot)
            for c in show.cues:
                if isinstance(c, GroupCue) and c.id in self._prev_children:
                    c.children = list(self._prev_children[c.id])
            self._model.refresh_all()
            if self._table is not None:
                row = self._model.row_for_cue(self._cue_id)
                if row >= 0:
                    self._table.selectRow(row)


class CueSnapshotCommand(QUndoCommand):
    """QUndoCommand restoring a full cue snapshot for any inspector edit."""

    def __init__(
        self,
        win: "ShowCueMainWindow",
        cue_id: str,
        before_cue: BaseCue,
        after_cue: BaseCue,
        text: str = "Edit Inspector",
    ) -> None:
        super().__init__(text)
        self.win = win
        self.cue_id = cue_id
        self.before_cue = copy.deepcopy(before_cue)
        self.after_cue = copy.deepcopy(after_cue)
        self._skip_first_redo = True

    def _apply(self, snap: BaseCue) -> None:
        show = self.win.engine.show
        idx = show.cue_index(self.cue_id)
        if idx < 0:
            return
        restored = copy.deepcopy(snap)
        show.cues[idx] = restored
        self.win._cue_snapshots[self.cue_id] = copy.deepcopy(snap)
        self.win._restoring_undo = True
        try:
            self.win.cue_model.refresh_all()
            row = self.win.cue_model.row_for_cue(self.cue_id)
            if row >= 0:
                self.win.cue_table.selectRow(row)
            self.win._sync_inspector_to_cue(restored)
        finally:
            self.win._restoring_undo = False

    def undo(self) -> None:
        self._apply(self.before_cue)

    def redo(self) -> None:
        if self._skip_first_redo:
            self._skip_first_redo = False
            return
        self._apply(self.after_cue)


class ShowPatchSnapshotCommand(QUndoCommand):
    """QUndoCommand restoring Light Patch, Fixture Groups, Custom Profiles, and Surfaces."""

    def __init__(
        self,
        win: "ShowCueMainWindow",
        before_snap: dict[str, Any],
        after_snap: dict[str, Any],
        text: str = "Edit Patch",
    ) -> None:
        super().__init__(text)
        self.win = win
        self.before_snap = copy.deepcopy(before_snap)
        self.after_snap = copy.deepcopy(after_snap)
        self._skip_first_redo = True

    def _apply(self, snap: dict[str, Any]) -> None:
        show = self.win.engine.show
        show.patch = copy.deepcopy(snap["patch"])
        show.fixture_groups = copy.deepcopy(snap["fixture_groups"])
        show.custom_profiles = copy.deepcopy(snap["custom_profiles"])
        show.surfaces = copy.deepcopy(snap["surfaces"])
        if "zones" in snap:
            show.zones = copy.deepcopy(snap["zones"])
        if "chase_presets" in snap:
            show.chase_presets = copy.deepcopy(snap["chase_presets"])
        self.win._patch_snapshot = copy.deepcopy(snap)
        self.win._restoring_undo = True
        try:
            self.win.artnet.configure_from_show(show)
            self.win.light_inspector.bind_show(show)
            sel = self.win._selected_cue()
            if sel is not None:
                self.win._sync_inspector_to_cue(sel)
        finally:
            self.win._restoring_undo = False

    def undo(self) -> None:
        self._apply(self.before_snap)

    def redo(self) -> None:
        if self._skip_first_redo:
            self._skip_first_redo = False
            return
        self._apply(self.after_snap)


class ReencodeOptionsDialog(QDialog):
    """Dialog allowing the user to pick target resolution, quality, and deinterlace before H.264 encode."""

    def __init__(self, filename: str, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Re-encode Video for Intel HD 4000")
        layout = QFormLayout(self)

        layout.addRow(QLabel(f"Source: {filename}"))
        self.res_combo = QComboBox()
        for label, dims in RESOLUTION_PRESETS.items():
            self.res_combo.addItem(label, dims)

        self.crf_combo = QComboBox()
        self.crf_combo.addItem("High Quality (CRF 18)", 18)
        self.crf_combo.addItem("Balanced (CRF 20)", 20)
        self.crf_combo.addItem("Compact / Fast (CRF 23)", 23)

        self.deint_chk = make_toggle_button("Deinterlace (yadif)")
        layout.addRow("Output Resolution:", self.res_combo)
        layout.addRow("Encoding Quality:", self.crf_combo)
        layout.addRow("", self.deint_chk)

        btns = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        btns.accepted.connect(self.accept)
        btns.rejected.connect(self.reject)
        layout.addRow(btns)

    def selected_options(self) -> tuple[tuple[int, int] | None, int, bool]:
        return (
            self.res_combo.currentData(),
            int(self.crf_combo.currentData() or 18),
            self.deint_chk.isChecked(),
        )


class ResizeMediaDialog(QDialog):
    """Offer to resize an image or video that exceeds 1080p."""

    def __init__(self, filename: str, width: int, height: int, is_image: bool, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Media Exceeds 1080p")
        self.choice = "keep"
        layout = QVBoxLayout(self)
        kind_lbl = "Image" if is_image else "Video"
        layout.addWidget(
            QLabel(
                f"{kind_lbl} '{filename}' is {width}×{height}, which exceeds 1080p.\n"
                "Resizing improves playback smoothness and reduces memory usage."
            )
        )
        form = QFormLayout()
        self.res_combo = QComboBox()
        for label, dims in RESOLUTION_PRESETS.items():
            if dims is not None:
                self.res_combo.addItem(label, dims)
        form.addRow("Target Size:", self.res_combo)
        layout.addLayout(form)

        row_btns = QHBoxLayout()
        resize_btn = QPushButton("Resize")
        keep_btn = QPushButton("Keep Original")
        skip_btn = QPushButton("Skip")
        resize_btn.setDefault(True)
        resize_btn.clicked.connect(lambda: self._finish("resize"))
        keep_btn.clicked.connect(lambda: self._finish("keep"))
        skip_btn.clicked.connect(lambda: self._finish("cancel"))
        row_btns.addWidget(resize_btn)
        row_btns.addWidget(keep_btn)
        row_btns.addWidget(skip_btn)
        layout.addLayout(row_btns)

    def _finish(self, choice: str) -> None:
        self.choice = choice
        if choice == "cancel":
            self.reject()
        else:
            self.accept()

    def target_resolution(self) -> tuple[int, int]:
        return self.res_combo.currentData() or (1920, 1080)


class ShowSettingsDialog(QDialog):
    """Non-modal Show Settings dialog: General/Buses and Per-Cue-Type Defaults."""

    settings_applied = Signal()

    def __init__(self, show: Show, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Show Settings & Defaults")
        self.setModal(False)
        self.resize(520, 460)
        self._show = show
        root_l = QVBoxLayout(self)
        tabs = QTabWidget()

        # Tab 1: General, Art-Net & Audio Buses
        gen_w = QWidget()
        layout = QFormLayout(gen_w)
        self.ip_edit = QLineEdit(show.settings.artnet_interface_ip)
        self.ip_edit.setToolTip("Local network adapter IP on this computer (0.0.0.0 = auto)")
        self.subnet_edit = QLineEdit(getattr(show.settings, "artnet_subnet_mask", "255.255.255.0"))
        self.target_edit = QLineEdit(show.settings.artnet_targets.get("0", "192.168.0.123"))
        self.target_edit.setToolTip("IP address of your Art-Net DMX node/device for Universe 0")
        self.auto_number_chk = make_toggle_button("Auto-number new cues")
        self.auto_number_chk.setChecked(bool(getattr(show.settings, "auto_number_cues", True)))
        self.bus_main_edit = QLineEdit(show.settings.audio_buses.get("Main L/R", "default"))

        self.audition_audio_combo = QComboBox()
        self.audition_audio_combo.setEditable(True)
        for dev_id, dev_label in discover_audio_output_devices():
            self.audition_audio_combo.addItem(dev_label, dev_id)
        cur_aud_dev = show.settings.audition_audio_device or "default"
        idx_aud = self.audition_audio_combo.findData(cur_aud_dev)
        if idx_aud >= 0:
            self.audition_audio_combo.setCurrentIndex(idx_aud)
        else:
            self.audition_audio_combo.addItem(cur_aud_dev, cur_aud_dev)
            self.audition_audio_combo.setCurrentIndex(self.audition_audio_combo.count() - 1)

        self.audition_video_combo = QComboBox()
        self.audition_video_combo.addItem("Operator Preview Only", -1)
        for d_idx, scr in enumerate(QGuiApplication.screens()):
            g = scr.geometry()
            self.audition_video_combo.addItem(f"Display {d_idx}: {scr.name()} ({g.width()}x{g.height()})", d_idx)
        cur_vid_disp = int(getattr(show.settings, "audition_video_display", -1))
        idx_vid = self.audition_video_combo.findData(cur_vid_disp)
        self.audition_video_combo.setCurrentIndex(max(0, idx_vid))

        self.panic_spin = QSpinBox()
        self.panic_spin.setRange(0, 15000)
        self.panic_spin.setSuffix(" ms")
        self.panic_spin.setValue(show.settings.panic_fade_ms)
        self.double_esc_lights_combo = QComboBox()
        self.double_esc_lights_combo.addItem("Ignore Lights", False)
        self.double_esc_lights_combo.addItem("Blackout Lights", True)
        self.double_esc_lights_combo.setToolTip(
            "Choose whether pressing Escape twice quickly hard-blackouts lights or ignores lights."
        )
        cur_dbl_esc = bool(getattr(show.settings, "double_esc_blackout_lights", False))
        self.double_esc_lights_combo.setCurrentIndex(1 if cur_dbl_esc else 0)
        self.go_hk_edit = HotkeyEdit()
        self.go_hk_edit.setText(str(getattr(show.settings, "go_hotkey", "") or ""))
        self.go_hk_edit.setPlaceholderText("Optional (e.g. Right, PgDown)")
        self.go_hk_edit.setToolTip("Additional key/combo that triggers GO (handy for presentation clickers).")
        self.stop_hk_edit = HotkeyEdit()
        self.stop_hk_edit.setText(str(getattr(show.settings, "stop_hotkey", "") or ""))
        self.stop_hk_edit.setPlaceholderText("Optional (e.g. Left, PgUp)")
        self.stop_hk_edit.setToolTip("Additional key/combo that triggers STOP / Panic.")
        self.prev_cue_hk_edit = HotkeyEdit()
        self.prev_cue_hk_edit.setText(str(getattr(show.settings, "prev_cue_hotkey", "") or ""))
        self.prev_cue_hk_edit.setPlaceholderText("Optional (e.g. Up, Left)")
        self.prev_cue_hk_edit.setToolTip("Key/combo to move selection up to the previous cue.")
        self.next_cue_hk_edit = HotkeyEdit()
        self.next_cue_hk_edit.setText(str(getattr(show.settings, "next_cue_hotkey", "") or ""))
        self.next_cue_hk_edit.setPlaceholderText("Optional (e.g. Down, Right)")
        self.next_cue_hk_edit.setToolTip("Key/combo to move selection down to the next cue.")
        self.debounce_spin = QSpinBox()
        self.debounce_spin.setRange(0, 9999)
        self.debounce_spin.setSuffix(" ms")
        self.debounce_spin.setToolTip("Prevents accidental double-taps of Spacebar/GO (set to 0 ms to disable)")
        self.debounce_spin.setValue(show.settings.go_debounce_ms)

        layout.addRow("Art-Net Interface IP:", self.ip_edit)
        layout.addRow("Art-Net Subnet Mask:", self.subnet_edit)
        layout.addRow("Universe 0 Target IP:", self.target_edit)
        layout.addRow("Bus 'Main L/R' Sink:", self.bus_main_edit)
        layout.addRow("Audition Audio Out:", self.audition_audio_combo)
        layout.addRow("Audition Video Out:", self.audition_video_combo)
        layout.addRow("Stop Fade Duration:", self.panic_spin)
        layout.addRow("Double-Esc Lights:", self.double_esc_lights_combo)
        layout.addRow("Extra GO Key (Clicker):", self.go_hk_edit)
        layout.addRow("Extra STOP Key (Clicker):", self.stop_hk_edit)
        layout.addRow("Previous Cue Key (Up):", self.prev_cue_hk_edit)
        layout.addRow("Next Cue Key (Down):", self.next_cue_hk_edit)
        layout.addRow("Trigger GO Safety (Debounce):", self.debounce_spin)
        layout.addRow("Cue Numbering:", self.auto_number_chk)
        tabs.addTab(gen_w, "General & Buses")

        # Tab 2: Compartmentalized Per-Cue-Type Defaults
        def_scroll = QScrollArea()
        def_scroll.setWidgetResizable(True)
        def_w = QWidget()
        def_l = QFormLayout(def_w)

        self.def_fade_ms = QSpinBox()
        self.def_fade_ms.setRange(0, 60000)
        self.def_fade_ms.setSuffix(" ms")
        self.def_fade_ms.setValue(show.settings.default_fade_ms)
        self.def_fade_curve = QComboBox()
        self.def_fade_curve.addItems(["s_curve", "linear"])
        self.def_fade_curve.setCurrentText(show.settings.default_fade_curve)
        self.def_fade_db = QDoubleSpinBox()
        self.def_fade_db.setRange(-60.0, 24.0)
        self.def_fade_db.setSuffix(" dB")
        self.def_fade_db.setValue(show.settings.default_fade_audio_db)
        self.def_fade_op = QSpinBox()
        self.def_fade_op.setRange(0, 100)
        self.def_fade_op.setSuffix("%")
        self.def_fade_op.setValue(int(round(show.settings.default_fade_video_opacity * 100)))
        self.def_fade_stop = make_toggle_button("Stop target after fade")
        self.def_fade_stop.setChecked(show.settings.default_fade_stop)
        self.def_aud_gain = QSpinBox()
        self.def_aud_gain.setRange(-55, 24)
        self.def_aud_gain.setSuffix(" dB")
        self.def_aud_gain.setValue(int(round(show.settings.default_audio_gain_db)))
        self.def_aud_fade_in = QSpinBox()
        self.def_aud_fade_in.setRange(0, 60000)
        self.def_aud_fade_in.setSuffix(" ms")
        self.def_aud_fade_in.setValue(int(show.settings.default_audio_fade_in_ms))
        self.def_aud_fade_out = QSpinBox()
        self.def_aud_fade_out.setRange(0, 60000)
        self.def_aud_fade_out.setSuffix(" ms")
        self.def_aud_fade_out.setValue(int(show.settings.default_audio_fade_out_ms))
        self.def_follow = QComboBox()
        self.def_follow.addItems(["none", "auto_continue", "auto_follow"])
        self.def_follow.setCurrentText(show.settings.default_follow_mode)
        self.def_light_fade = QSpinBox()
        self.def_light_fade.setRange(0, 60000)
        self.def_light_fade.setSuffix(" ms")
        self.def_light_fade.setValue(show.settings.default_light_fade_ms)

        def_l.addRow("Default Fade Duration:", self.def_fade_ms)
        def_l.addRow("Default Fade Curve:", self.def_fade_curve)
        def_l.addRow("Default Fade Audio Target:", self.def_fade_db)
        def_l.addRow("Default Fade Video Opacity:", self.def_fade_op)
        def_l.addRow("", self.def_fade_stop)
        def_l.addRow("Default Audio Gain:", self.def_aud_gain)
        def_l.addRow("Default Audio Fade In:", self.def_aud_fade_in)
        def_l.addRow("Default Audio Fade Out:", self.def_aud_fade_out)
        def_l.addRow("Default Light Fade:", self.def_light_fade)
        def_l.addRow("Fallback Follow Mode:", self.def_follow)

        self.follow_by_type_combos: dict[str, QComboBox] = {}
        for ctype in ("audio", "video", "image", "text", "light", "chase", "group", "fade", "start", "stop", "load", "goto", "devamp", "wait", "osc", "memo"):
            cb = QComboBox()
            cb.addItems(["none", "auto_continue", "auto_follow"])
            cb.setCurrentText(show.settings.default_follow_by_type.get(ctype, show.settings.default_follow_mode))
            self.follow_by_type_combos[ctype] = cb
            def_l.addRow(f"{ctype.capitalize()} Follow:", cb)
        def_scroll.setWidget(def_w)
        tabs.addTab(def_scroll, "Per-Cue Defaults")

        root_l.addWidget(tabs, 1)
        btns = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        btns.button(QDialogButtonBox.Save).clicked.connect(self._on_ok_clicked)
        btns.rejected.connect(self.close)
        root_l.addWidget(btns)

    def _on_ok_clicked(self) -> None:
        self.apply()
        self.settings_applied.emit()
        self.close()

    def apply(self) -> None:
        self._show.settings.artnet_interface_ip = self.ip_edit.text().strip() or "0.0.0.0"
        self._show.settings.artnet_subnet_mask = self.subnet_edit.text().strip() or "255.255.255.0"
        self._show.settings.artnet_targets["0"] = self.target_edit.text().strip() or "192.168.0.123"
        self._show.settings.auto_number_cues = self.auto_number_chk.isChecked()
        self._show.settings.audio_buses["Main L/R"] = self.bus_main_edit.text().strip() or "default"
        aud_idx = self.audition_audio_combo.currentIndex()
        aud_txt = self.audition_audio_combo.currentText().strip()
        if aud_idx >= 0 and aud_txt == self.audition_audio_combo.itemText(aud_idx):
            aud_data = self.audition_audio_combo.itemData(aud_idx)
            self._show.settings.audition_audio_device = str(aud_data or "default")
        else:
            self._show.settings.audition_audio_device = aud_txt or "default"
        vid_data = self.audition_video_combo.currentData()
        self._show.settings.audition_video_display = int(vid_data) if vid_data is not None else -1
        self._show.settings.panic_fade_ms = self.panic_spin.value()
        self._show.settings.double_esc_blackout_lights = bool(self.double_esc_lights_combo.currentData())
        self._show.settings.go_hotkey = self.go_hk_edit.text().strip()
        self._show.settings.stop_hotkey = self.stop_hk_edit.text().strip()
        self._show.settings.prev_cue_hotkey = self.prev_cue_hk_edit.text().strip()
        self._show.settings.next_cue_hotkey = self.next_cue_hk_edit.text().strip()
        self._show.settings.go_debounce_ms = self.debounce_spin.value()
        self._show.settings.default_fade_ms = self.def_fade_ms.value()
        self._show.settings.default_fade_curve = self.def_fade_curve.currentText()
        self._show.settings.default_fade_audio_db = float(self.def_fade_db.value())
        self._show.settings.default_fade_video_opacity = self.def_fade_op.value() / 100.0
        self._show.settings.default_fade_stop = self.def_fade_stop.isChecked()
        self._show.settings.default_audio_gain_db = float(self.def_aud_gain.value())
        self._show.settings.default_audio_fade_in_ms = self.def_aud_fade_in.value()
        self._show.settings.default_audio_fade_out_ms = self.def_aud_fade_out.value()
        self._show.settings.default_follow_mode = self.def_follow.currentText()
        self._show.settings.default_light_fade_ms = self.def_light_fade.value()
        for ctype, cb in self.follow_by_type_combos.items():
            self._show.settings.default_follow_by_type[ctype] = cb.currentText()


class _ColoredTabBar(QTabBar):
    """QTabBar painting distinct, muted, zero-glare per-tab colors."""

    def __init__(self, palette_map: dict[str, tuple[str, str]], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._palette_map = palette_map
        self.setExpanding(False)

    def paintEvent(self, _event) -> None:  # noqa: N802
        from PySide6.QtGui import QColor, QFont, QPainter, QPen

        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        cur = self.currentIndex()
        for i in range(self.count()):
            rect = self.tabRect(i).adjusted(2, 2, -2, 0)
            text = self.tabText(i)
            bg_hex, accent_hex = self._palette_map.get(text, ("#2b313a", "#5f6b7a"))
            bg = QColor(bg_hex)
            accent = QColor(accent_hex)
            selected = i == cur

            if selected:
                fill = bg
                border = accent
                txt_color = QColor("#f0f4fa")
                bar_h = 3
            else:
                fill = bg.darker(155)
                border = QColor("#2a3038")
                txt_color = QColor("#b8c2cf")
                bar_h = 2

            painter.setPen(QPen(border, 1))
            painter.setBrush(fill)
            painter.drawRoundedRect(rect, 5, 5)

            # Top accent bar
            accent_rect = rect.adjusted(1, 0, -1, -(rect.height() - bar_h))
            painter.setPen(Qt.NoPen)
            painter.setBrush(accent if selected else accent.darker(145))
            painter.drawRect(accent_rect)

            f = QFont(self.font())
            f.setBold(selected)
            painter.setFont(f)
            painter.setPen(txt_color)
            painter.drawText(rect.adjusted(4, 2, -4, 0), Qt.AlignCenter, text)
        painter.end()


class ShowCueMainWindow(QMainWindow):
    """Main ShowCue booth control window."""

    _transcode_finished = Signal(bool, str, str, object)  # ok, out_path, msg, target_cue
    _visual_cue_triggered = Signal(str)  # cue_id (thread-safe stage window open)
    _web_mapping_changed = Signal(str)  # reason: "test_pattern" | "point" | "reset"
    _web_layout_changed = Signal(object)  # normalized panel_layout dict
    _joystick_status_dirty = Signal()

    def __init__(
        self,
        show_path: str | Path | None = None,
        safe_mode: bool = False,
        start_artnet: bool = True,
    ) -> None:
        super().__init__()
        self.setWindowTitle("QCue — Live Show Control")
        self.resize(1400, 800)

        self._show_path: Path | None = Path(show_path) if show_path else None
        self._safe_mode = safe_mode
        self._editor_active = False

        show = load_show(self._show_path) if (self._show_path and self._show_path.exists()) else create_default_show()
        project_root = self._show_path.parent if self._show_path else None

        self.artnet = ArtNetEngine(enable_socket=not safe_mode)
        self.artnet.configure_from_show(show)
        self.audio = AudioEngine(show=show)
        self.audio.configure(show, project_root=project_root)
        self.video = VideoStageManager(show=show)
        self.video.configure(show, project_root=project_root)
        self.osc_midi = OscMidiBridge()
        self.joystick = JoystickEngine(
            artnet=self.artnet,
            on_status_changed=self._joystick_status_dirty.emit,
        )
        self.joystick.configure_from_show(show)

        if start_artnet and not safe_mode:
            self.artnet.start()
            self.osc_midi.start()
        if not safe_mode:
            self.joystick.init_hardware()

        self.engine = CueEngine(show=show, artnet=self.artnet, audio=self.audio, video=self.video)
        self.engine.set_joystick_engine(self.joystick)
        self._joystick_status_dirty.connect(self._update_joystick_status_indicator)
        self.undo_stack = QUndoStack(self)
        self._cue_snapshots: dict[str, dict[str, Any]] = {}
        self._patch_snapshot: dict[str, Any] = {}
        self._restoring_undo = False
        self._actions_since_autosave = 0
        self.AUTOSAVE_ACTION_INTERVAL = 20
        self.undo_stack.indexChanged.connect(self._on_undo_index_changed)
        self.stage_window: StageOutputWindow | None = None
        self.audition_stage_window: StageOutputWindow | None = None
        self._prev_play_state: tuple[str, CueState] | None = None

        self._build_ui()
        self._setup_shortcuts()
        self._bind_show_to_ui()
        for combo in self.findChildren(QComboBox):
            combo.activated.connect(lambda _i, c=combo: self._on_combo_activated(c))

        mod = "Cmd" if sys.platform == "darwin" else "Ctrl"
        self._lock_toast = QLabel(f"🔒 Show is Locked — Unlock [{mod}+L] to edit", self)
        self._lock_toast.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self._lock_toast.setStyleSheet(
            "background-color: rgba(45, 32, 8, 235); color: #FFD166; border: 1px solid #E5A00D; "
            "border-radius: 6px; padding: 6px 12px; font-weight: 700;"
        )
        self._lock_toast.adjustSize()
        self._lock_toast.hide()
        self._lock_toast_timer = QTimer(self)
        self._lock_toast_timer.setSingleShot(True)
        self._lock_toast_timer.timeout.connect(self._lock_toast.hide)

        # 50Hz / 20ms deterministic engine tick + waveform/preview repaint
        self._tick_timer = QTimer(self)
        self._tick_timer.setInterval(20)
        self._tick_timer.timeout.connect(self._on_tick)
        self._tick_timer.start()

        app = QApplication.instance()
        if app is not None:
            app.focusChanged.connect(self._on_focus_changed)
            app.installEventFilter(self)

        self.engine.set_callbacks(
            on_state_change=self._on_engine_state_change,
            on_notice=self._show_notice,
        )
        self.video.set_on_visual_idle(self._on_visual_layers_idle)
        self._display_blackout_active = False
        self._active_progress_dlg: QProgressDialog | None = None
        self._transcode_finished.connect(self._on_transcode_finished)

    def _build_ui(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        outer = QVBoxLayout(central)
        outer.setContentsMargins(6, 6, 6, 6)
        outer.setSpacing(6)

        # --- Top Toolbar (Compact 2-row layout so window never stretches ultra-wide) ---
        toolbar = QFrame()
        toolbar.setObjectName("TopToolbar")
        tb_outer = QVBoxLayout(toolbar)
        tb_outer.setContentsMargins(8, 5, 8, 5)
        tb_outer.setSpacing(4)
        tb_row1 = QHBoxLayout()
        tb_row1.setSpacing(6)
        tb_row2 = QHBoxLayout()
        tb_row2.setSpacing(6)

        self.go_btn = QPushButton("GO\n[Space]")
        self.go_btn.setObjectName("GoButton")
        self.go_btn.setFixedSize(112, 62)
        self.panic_btn = QPushButton("STOP\n[Esc]")
        self.panic_btn.setObjectName("PanicButton")
        self.panic_btn.setFixedSize(112, 62)
        self.load_btn = QPushButton("Load [L]")
        self.pause_btn = QPushButton("Pause [P]")
        self.preview_btn = QPushButton("Preview [V]")
        self.audition_btn = QPushButton("Audition")
        self.audition_btn.setCheckable(True)
        mod = "Cmd" if sys.platform == "darwin" else "Ctrl"
        self.blackout_btn = QPushButton(f"Blackout [{mod}+B]")
        self.blackout_btn.setCheckable(True)
        self.lock_btn = QPushButton(f"Show Lock [{mod}+L]")
        self.lock_btn.setCheckable(True)

        self.add_cue_btn = QPushButton("+ Add Cue")
        self.group_sel_btn = QPushButton("Group Sel")
        self.group_sel_btn.setToolTip(f"Wrap selected cues into a QLab-style Timeline or Playlist Group ({mod}+G)")
        grp_menu = QMenu(self)
        act_grp_tl = grp_menu.addAction("Group Selected -> Timeline (Start All)")
        act_grp_pl = grp_menu.addAction("Group Selected -> Playlist (Sequential)")
        act_grp_ug = grp_menu.addAction("Ungroup Selected")
        act_grp_tl.triggered.connect(lambda: self._group_selected_cues(GroupMode.TIMELINE.value))
        act_grp_pl.triggered.connect(lambda: self._group_selected_cues(GroupMode.PLAYLIST.value))
        act_grp_ug.triggered.connect(self._ungroup_selected)
        self.group_sel_btn.setMenu(grp_menu)
        self.auto_num_chk = make_toggle_button("Auto-#")
        self.auto_num_chk.setToolTip("Automatically assign sequential cue numbers to added/dropped cues")
        add_menu = QMenu(self)
        for label, ctype in (
            ("Audio Cue", "audio"),
            ("Video Cue", "video"),
            ("Image Cue", "image"),
            ("Text Cue", "text"),
            ("Light Cue", "light"),
            ("Chase Cue", "chase"),
            ("Group Cue", "group"),
            ("Start Cue", "start"),
            ("Fade Cue", "fade"),
            ("Devamp Cue", "devamp"),
            ("Load Cue", "load"),
            ("Stop Cue", "stop"),
            ("Goto Cue", "goto"),
            ("Wait Cue", "wait"),
            ("OSC Cue", "osc"),
            ("Memo Cue", "memo"),
        ):
            act = add_menu.addAction(label)
            act.triggered.connect(lambda _=False, t=ctype: self._add_cue(t))
        self.add_cue_btn.setMenu(add_menu)

        self.artnet_led = QLabel("● 40Hz Art-Net")
        self.artnet_led.setToolTip("Cumulative 40Hz Art-Net DMX packets transmitted")
        self.artnet_led.setStyleSheet("color: #50C878; font-weight: 700;")
        self.spacebar_led = QLabel("SPACEBAR ARMED")
        self.spacebar_led.setToolTip("Press Esc to exit text input and re-arm Spacebar")
        self.spacebar_led.setStyleSheet(
            "background-color: #1E5631; color: #E6ECE8; padding: 3px 8px; border-radius: 3px; font-weight: 700;"
        )

        self.toggle_inspector_btn = QPushButton("▾ Inspector")
        self.toggle_inspector_btn.setCheckable(True)
        self.toggle_inspector_btn.setToolTip("Quick hide/show bottom inspector panel")
        self.toggle_inspector_btn.toggled.connect(self._toggle_inspector_panel)
        bar_h = self.toggle_inspector_btn.sizeHint().height()
        armed_w = self.spacebar_led.sizeHint().width()
        self.spacebar_led.setText("TEXT INPUT")
        text_w = self.spacebar_led.sizeHint().width()
        self.spacebar_led.setText("SPACEBAR ARMED")
        self.spacebar_led.setFixedWidth(max(armed_w, text_w))
        self.spacebar_led.setFixedHeight(bar_h)
        self.spacebar_led.setAlignment(Qt.AlignCenter)
        self.artnet_led.setFixedHeight(bar_h)
        self.artnet_led.setFixedWidth(170)
        self.artnet_led.setAlignment(Qt.AlignRight | Qt.AlignVCenter)

        tb_row1.setAlignment(Qt.AlignBottom)
        for w in (
            self.go_btn,
            self.panic_btn,
        ):
            tb_row1.addWidget(w, 0, Qt.AlignVCenter)
        for w in (
            self.add_cue_btn,
            self.group_sel_btn,
            self.auto_num_chk,
            self.load_btn,
            self.pause_btn,
            self.preview_btn,
            self.audition_btn,
            self.blackout_btn,
            self.lock_btn,
        ):
            tb_row1.addWidget(w, 0, Qt.AlignBottom)
        tb_row1.addStretch(1)
        tb_row1.addWidget(self.toggle_inspector_btn, 0, Qt.AlignBottom)
        tb_row1.addWidget(self.spacebar_led, 0, Qt.AlignBottom)
        tb_row1.addWidget(self.artnet_led, 0, Qt.AlignBottom)

        tb_outer.addLayout(tb_row1)
        outer.addWidget(toolbar)

        # --- Center: Cue Table + Collapsible Active/Running Cues Sidebar ---
        v_split = QSplitter(Qt.Vertical)
        h_split = QSplitter(Qt.Horizontal)

        self.cue_model = CueTableModel(self.engine, self)
        self.cue_model.cue_edited.connect(self._on_cue_field_edited)
        self.cue_table = CueTableView(self.engine, self)
        self.cue_table.setModel(self.cue_model)
        self.cue_table.editor_active_changed.connect(self._on_editor_active_changed)
        self.cue_table.move_cue_requested.connect(self._on_move_cue_requested)
        self.cue_table.drop_into_group_requested.connect(self._on_drop_into_group)
        self.cue_table.files_dropped.connect(self.import_dropped_files)
        self.cue_table.group_selected_requested.connect(self._group_selected_cues)
        self.cue_table.ungroup_selected_requested.connect(self._ungroup_selected)
        self.cue_table.remove_from_group_requested.connect(self._remove_selected_from_group)
        self.cue_table.toggle_group_expanded_requested.connect(self._toggle_group_expanded)
        self.cue_table.add_to_cards_requested.connect(self._add_selected_cues_to_cards)
        self.cue_table.retarget_cue_requested.connect(self._on_retarget_cue)
        self.cue_table.selectionModel().currentRowChanged.connect(self._on_table_row_changed)
        self.cue_table.clicked.connect(self._on_table_clicked)

        sidebar = QFrame()
        sidebar.setObjectName("ActiveSidebar")
        sidebar.setMinimumWidth(240)
        sb_layout = QVBoxLayout(sidebar)
        sb_layout.setContentsMargins(6, 6, 6, 6)
        sb_header = QLabel("Active / Running Cues")
        sb_header.setStyleSheet("font-weight: 700; color: #50C878;")
        self.active_list = QListWidget()
        sb_btns = QHBoxLayout()
        self.sb_pause_btn = QPushButton("Pause / Resume All")
        sb_btns.addWidget(self.sb_pause_btn)
        sb_layout.addWidget(sb_header)
        sb_layout.addWidget(self.active_list, 1)
        sb_layout.addLayout(sb_btns)

        h_split.addWidget(self.cue_table)
        h_split.addWidget(sidebar)
        h_split.setStretchFactor(0, 4)
        h_split.setStretchFactor(1, 1)

        # --- Bottom Tabbed Inspector ---
        inspector_frame = QFrame()
        inspector_frame.setObjectName("InspectorPanel")
        insp_layout = QVBoxLayout(inspector_frame)
        insp_layout.setContentsMargins(4, 4, 4, 4)
        self.inspector_tabs = QTabWidget()
        tab_colors = {
            "Basics": ("#3b4d63", "#6f96c4"),    # Slate blue-grey
            "Audio": ("#264d47", "#4ca899"),     # Muted teal
            "Video": ("#43355c", "#8c72bf"),     # Muted plum
            "Lighting": ("#544021", "#c99b4a"),  # Muted amber
            "Specials": ("#5c441c", "#e0a938"),  # Warm gold
            "Groups": ("#374a2c", "#76a35b"),    # Muted sage
            "OSC": ("#54332a", "#bf715c"),       # Muted terracotta
            "Cards": ("#4d3145", "#b06c9b"),     # Muted dusty rose
            "Remote": ("#27404f", "#5ca8d6"),    # Muted steel blue
        }
        self.inspector_tabs.setTabBar(_ColoredTabBar(tab_colors, self.inspector_tabs))
        self.inspector_tabs.setElideMode(Qt.ElideNone)
        self.inspector_tabs.tabBar().setExpanding(False)

        self.basics_tab = self._build_basics_tab()
        self.audio_inspector = AudioInspectorWidget(self.audio, self)
        self.surface_editor = SurfaceEditorWidget(self.video, self)
        self.stage_display_combo = self.surface_editor.display_combo
        self.stage_mode_combo = self.surface_editor.stage_mode_combo
        self._populate_toolbar_displays(set_default_mode=True)
        self.light_inspector = LightInspectorWidget(self.artnet, self, joystick_engine=self.joystick)
        self.specials_inspector = SpecialsInspectorWidget(
            is_special_active=self.engine.is_special_lx_active,
            validate_hotkey=self._validate_special_hotkey,
            parent=self,
        )
        self.group_inspector = GroupInspectorWidget(self)
        self.cards_inspector = CardsInspectorWidget(
            on_trigger_cue=self._trigger_card_cue,
            is_special_active=self.engine.is_special_lx_active,
            parent=self,
        )
        self.remote_access_inspector = RemoteAccessInspectorWidget(
            web_remote=getattr(self, "web_remote", None), parent=self
        )
        self.fade_inspector = self._build_fade_tab()
        self.osc_inspector = self._build_osc_tab()

        self.inspector_tabs.addTab(self.basics_tab, "Basics")
        self.inspector_tabs.addTab(self.audio_inspector, "Audio")
        self.inspector_tabs.addTab(self.surface_editor, "Video")
        self.inspector_tabs.addTab(self.light_inspector, "Lighting")
        self.inspector_tabs.addTab(self.specials_inspector, "Specials")
        self.inspector_tabs.addTab(self.group_inspector, "Groups")
        self.inspector_tabs.addTab(self.osc_inspector, "OSC")
        self.inspector_tabs.addTab(self.cards_inspector, "Cards")
        self.inspector_tabs.addTab(self.remote_access_inspector, "Remote")

        insp_layout.addWidget(self.inspector_tabs)

        v_split.addWidget(h_split)
        self._inspector_frame = inspector_frame
        v_split.addWidget(inspector_frame)
        v_split.setStretchFactor(0, 3)
        v_split.setStretchFactor(1, 2)
        outer.addWidget(v_split, 1)

        # Menu bar
        file_menu = self.menuBar().addMenu("&File")
        mgr_act = QAction("Saved Shows Manager...", self)
        mgr_act.triggered.connect(self._open_saved_shows_manager)
        open_act = QAction("Open Show...", self)
        open_act.triggered.connect(self._open_show_dialog)
        save_act = QAction("Save Show", self)
        save_act.triggered.connect(self.save_current_show)
        save_as_act = QAction("Save Show As...", self)
        save_as_act.triggered.connect(self._save_show_as_dialog)
        bundle_act = QAction("Export Show Bundle (.zip)...", self)
        bundle_act.triggered.connect(self._export_show_bundle_dialog)
        settings_act = QAction("Show Settings...", self)
        settings_act.triggered.connect(self._open_settings_dialog)
        file_menu.addActions([mgr_act, open_act, save_act, save_as_act, bundle_act, settings_act])

        help_menu = self.menuBar().addMenu("&Help")
        guide_act = QAction("User Guide...", self)
        guide_act.setShortcut(QKeySequence.HelpContents)
        guide_act.triggered.connect(self._open_help_dialog)
        about_act = QAction("About QCue...", self)
        about_act.triggered.connect(self._open_about_dialog)
        help_menu.addAction(guide_act)
        help_menu.addSeparator()
        help_menu.addAction(about_act)

        # Wire toolbar actions
        self.go_btn.clicked.connect(self._trigger_go)
        self.panic_btn.clicked.connect(self.engine.panic)
        self.load_btn.clicked.connect(self._load_selected)
        self.pause_btn.clicked.connect(self._pause_selected)
        self.preview_btn.clicked.connect(self._preview_selected)
        self.audition_btn.toggled.connect(self.engine.set_audition_mode)
        self.blackout_btn.clicked.connect(self._toggle_blackout)
        self.stage_display_combo.currentIndexChanged.connect(self._on_toolbar_display_changed)
        self.stage_mode_combo.currentIndexChanged.connect(self._on_toolbar_display_changed)
        self.lock_btn.toggled.connect(self._set_show_locked)
        self.auto_num_chk.toggled.connect(self._set_auto_number)
        self.sb_pause_btn.clicked.connect(self._pause_sidebar_all)
        self.audio_inspector.set_seek_callback(self.engine.seek_cue)
        self.audio_inspector.cue_modified.connect(self._on_audio_cue_modified)
        self.surface_editor.show_modified.connect(self._on_visual_cue_modified)
        self.light_inspector.show_modified.connect(self._on_light_show_modified)
        self.light_inspector.record_cue_requested.connect(self._on_record_light_cue)
        self.light_inspector.update_cue_requested.connect(self._on_update_light_cue)
        self.light_inspector.record_chase_requested.connect(self._on_record_chase_cue)
        self.light_inspector.update_chase_requested.connect(self._on_update_chase_cue)
        self.light_inspector.create_special_requested.connect(self._on_create_special_lx)
        self.light_inspector.add_to_special_requested.connect(self._on_add_to_special_lx)
        self.specials_inspector.toggle_requested.connect(
            lambda sid: self.engine.toggle_special_lx(sid, source="ui")
        )
        self.specials_inspector.add_to_cards_requested.connect(self._on_add_specials_to_cards)
        self.specials_inspector.remove_requested.connect(self._on_remove_special_lx)
        self.specials_inspector.modified.connect(self._on_specials_modified)
        def _on_cues_changed(*_a) -> None:
            self.light_inspector.refresh_chase_targets()
            self.cards_inspector.refresh_cards()
            self._schedule_preflight()

        self.cue_model.rowsInserted.connect(_on_cues_changed)
        self.cue_model.rowsRemoved.connect(_on_cues_changed)
        self.cue_model.modelReset.connect(_on_cues_changed)
        self.cue_model.dataChanged.connect(_on_cues_changed)
        self.group_inspector.group_modified.connect(self._on_group_modified)
        self.group_inspector.ungroup_requested.connect(self._ungroup_group_id)
        self._visual_cue_triggered.connect(self._ensure_stage_window_for_cue_id)
        self.cards_inspector.modified.connect(self._on_cards_modified)
        self.cards_inspector.missing_cue_clicked.connect(
            lambda num: self.statusBar().showMessage(f"Broken card: cue '{num}' not found", 3500)
        )
        self.surface_editor.reencode_requested.connect(self._reencode_video_cue)
        self.surface_editor.video_file_chosen.connect(self._on_video_file_chosen)
        self.surface_editor.test_grid_chk.toggled.connect(self._on_test_pattern_toggled)
        self.surface_editor.image_file_chosen.connect(self._on_image_file_chosen)
        self.surface_editor.output_display_changed.connect(self._on_surface_display_changed)
        self.surface_editor.blackout_display_toggled.connect(self._toggle_display_blackout)

        self._preflight_timer = QTimer(self)
        self._preflight_timer.setSingleShot(True)
        self._preflight_timer.setInterval(150)
        self._preflight_timer.timeout.connect(self._run_passive_preflight)
        self.preflight_status_btn = QPushButton("✓ All Systems OK")
        self.preflight_status_btn.setCursor(Qt.PointingHandCursor)
        self.preflight_status_btn.setToolTip("Click for full pre-show preflight report (including codec check)")
        self.preflight_status_btn.setStyleSheet(
            "QPushButton { background: transparent; color: #7fb896; border: none; "
            "padding: 2px 8px; font-size: 11px; font-weight: 600; }"
            "QPushButton:hover { text-decoration: underline; }"
        )
        self.preflight_status_btn.clicked.connect(self._open_preflight_dialog)

        default_port = int(getattr(self.engine.show.settings, "web_remote_port", 7777) or 7777)
        self._web_mapping_changed.connect(self._on_web_mapping_changed)
        self._web_layout_changed.connect(self._on_web_layout_changed)
        saved_wr_layout: dict[str, Any] | None = None
        raw_wr_layout = QSettings("QCue", "ShowCue").value("web_remote_panel_layout", "")
        if isinstance(raw_wr_layout, str) and raw_wr_layout.strip():
            try:
                parsed = json.loads(raw_wr_layout)
                if isinstance(parsed, dict):
                    saved_wr_layout = parsed
            except json.JSONDecodeError:
                saved_wr_layout = None
        self.web_remote = WebRemoteServer(
            self.engine,
            port=default_port,
            on_mapping_changed=self._web_mapping_changed.emit,
            panel_layout=saved_wr_layout,
            on_layout_changed=self._web_layout_changed.emit,
            joystick_engine=self.joystick,
        )
        self.web_remote_url_label = QLabel()
        self.web_remote_url_label.setTextFormat(Qt.RichText)
        self.web_remote_url_label.setOpenExternalLinks(False)
        self.web_remote_url_label.setCursor(Qt.PointingHandCursor)
        self.web_remote_url_label.setToolTip("Click the address to copy it to the clipboard")
        self.web_remote_url_label.setStyleSheet("color: #9aa0a6; font-size: 11px; padding-right: 4px;")
        self.web_remote_url_label.linkActivated.connect(self._copy_web_remote_url)
        self.web_remote_port_spin = QSpinBox()
        self.web_remote_port_spin.setRange(1024, 65535)
        self.web_remote_port_spin.setValue(default_port)
        self.web_remote_port_spin.setFixedWidth(68)
        self.web_remote_port_spin.setToolTip("Web Remote HTTP port (changes apply immediately)")
        self.web_remote_port_spin.valueChanged.connect(self._on_web_remote_port_changed)
        self.joystick_status_btn = QPushButton("Joystick: Disarmed")
        self.joystick_status_btn.setCursor(Qt.PointingHandCursor)
        self.joystick_status_btn.setToolTip("Followspot Joystick status (click to open Lighting → Joystick)")
        self.joystick_status_btn.clicked.connect(self._focus_joystick_tab)
        self.statusBar().addPermanentWidget(self.joystick_status_btn)
        self.statusBar().addPermanentWidget(self.preflight_status_btn)
        self.statusBar().addPermanentWidget(self.web_remote_url_label)
        self.statusBar().addPermanentWidget(self.web_remote_port_spin)
        self._update_joystick_status_indicator()
        self._restart_web_remote(default_port)
        self._run_passive_preflight()
        self.statusBar().showMessage("QCue ready")

    def _build_fade_tab(self) -> QWidget:
        w = QWidget()
        layout = QFormLayout(w)
        self._syncing_fade = False
        self.f_audio_chk = make_toggle_button("Fade Audio Level (dB)")
        self.f_audio_db = QDoubleSpinBox()
        self.f_audio_db.setRange(-60.0, 24.0)
        self.f_audio_db.setSingleStep(1.0)
        self.f_audio_db.setValue(-60.0)
        self.f_audio_db.setSuffix(" dB")
        self.f_video_chk = make_toggle_button("Fade Video / Image Opacity (%)")
        self.f_video_op = QSpinBox()
        self.f_video_op.setRange(0, 100)
        self.f_video_op.setValue(0)
        self.f_video_op.setSuffix("%")
        self.f_dur_spin = QSpinBox()
        self.f_dur_spin.setRange(0, 60000)
        self.f_dur_spin.setSingleStep(250)
        self.f_dur_spin.setValue(1500)
        self.f_dur_spin.setSuffix(" ms")
        self.f_curve_combo = QComboBox()
        self.f_curve_combo.addItems(["s_curve", "linear"])
        self.f_stop_chk = make_toggle_button("Stop Target Cue When Fade Completes")

        layout.addRow(self.f_audio_chk, self.f_audio_db)
        layout.addRow(self.f_video_chk, self.f_video_op)
        layout.addRow("Fade Duration:", self.f_dur_spin)
        layout.addRow("Fade Curve:", self.f_curve_combo)
        layout.addRow("", self.f_stop_chk)

        for sig in (
            self.f_audio_chk.toggled,
            self.f_video_chk.toggled,
            self.f_dur_spin.valueChanged,
            self.f_curve_combo.currentTextChanged,
            self.f_stop_chk.toggled,
        ):
            sig.connect(lambda *_a: self._apply_fade_inspector())
        self.f_audio_db.valueChanged.connect(lambda _v: self._on_fade_audio_db_changed())
        self.f_video_op.valueChanged.connect(lambda _v: self._on_fade_video_op_changed())
        return w

    def _on_fade_audio_db_changed(self) -> None:
        if not getattr(self, "_syncing_fade", False) and not self.f_audio_chk.isChecked():
            self.f_audio_chk.blockSignals(True)
            self.f_audio_chk.setChecked(True)
            self.f_audio_chk.blockSignals(False)
        self._apply_fade_inspector()

    def _on_fade_video_op_changed(self) -> None:
        if not getattr(self, "_syncing_fade", False) and not self.f_video_chk.isChecked():
            self.f_video_chk.blockSignals(True)
            self.f_video_chk.setChecked(True)
            self.f_video_chk.blockSignals(False)
        self._apply_fade_inspector()

    def _apply_fade_inspector(self) -> None:
        if getattr(self, "_syncing_fade", False):
            return
        cue = self._selected_cue()
        if not isinstance(cue, FadeCue):
            return
        if self.engine.show.settings.show_locked:
            self.show_lock_toast()
            self._sync_inspector_to_cue(cue)
            return
        self._syncing_fade = True
        try:
            cue.audio_volume_db = float(self.f_audio_db.value()) if self.f_audio_chk.isChecked() else None
            cue.video_opacity = (self.f_video_op.value() / 100.0) if self.f_video_chk.isChecked() else None
            cue.fade_duration_ms = self.f_dur_spin.value()
            cue.duration_ms = cue.fade_duration_ms
            cue.fade_curve = self.f_curve_combo.currentText()
            cue.stop_target_when_done = self.f_stop_chk.isChecked()
            self.cue_model.refresh_cue(cue.id)
            self._commit_cue_inspector_undo(cue, "Edit Fade Cue")
        finally:
            self._syncing_fade = False

    def _build_osc_tab(self) -> QWidget:
        w = QWidget()
        outer_l = QVBoxLayout(w)
        outer_l.setContentsMargins(12, 12, 12, 12)
        outer_l.setSpacing(0)

        card_row = QHBoxLayout()
        card_row.setSpacing(14)
        card_style = (
            "QFrame#oscCard {"
            "  background-color: #1c1e21;"
            "  border: 1px solid #35383d;"
            "  border-radius: 8px;"
            "}"
            "QLabel#oscCardTitle {"
            "  color: #f1f3f4;"
            "  font-weight: 700;"
            "  font-size: 14px;"
            "  border: none;"
            "  border-bottom: 1px solid #2f3237;"
            "  padding-bottom: 6px;"
            "  background: transparent;"
            "}"
            "QLabel#oscFieldLabel {"
            "  color: #b0b7c0;"
            "  font-size: 13px;"
            "  font-weight: 500;"
            "  border: none;"
            "  background: transparent;"
            "}"
            "QLineEdit, QComboBox, QSpinBox {"
            "  background-color: #121417;"
            "  border: 1px solid #3a3e44;"
            "  border-radius: 5px;"
            "  color: #f1f3f4;"
            "  font-size: 13px;"
            "  padding: 5px 10px;"
            "  min-height: 22px;"
            "}"
            "QLineEdit:focus, QComboBox:focus, QSpinBox:focus {"
            "  border: 1px solid #bf715c;"
            "}"
            "QListWidget {"
            "  background-color: #121417;"
            "  border: 1px solid #3a3e44;"
            "  border-radius: 6px;"
            "  color: #e8eaed;"
            "  font-size: 13px;"
            "  padding: 4px;"
            "  outline: none;"
            "}"
            "QListWidget::item {"
            "  padding: 7px 10px;"
            "  border-radius: 4px;"
            "}"
            "QListWidget::item:selected {"
            "  background-color: #54332a;"
            "  color: #ffffff;"
            "}"
            "QListWidget::item:hover:!selected {"
            "  background-color: #26292e;"
            "}"
            "QPushButton {"
            "  background-color: #2a2d32;"
            "  border: 1px solid #3f434a;"
            "  border-radius: 5px;"
            "  color: #e8eaed;"
            "  font-size: 13px;"
            "  font-weight: 600;"
            "  padding: 6px 12px;"
            "  min-height: 22px;"
            "}"
            "QPushButton:hover:enabled {"
            "  background-color: #353940;"
            "  border-color: #555a63;"
            "}"
            "QPushButton:disabled {"
            "  color: #636870;"
            "  background-color: #1f2125;"
            "  border-color: #2d3035;"
            "}"
            "QPushButton#oscPrimaryBtn {"
            "  background-color: #6d3d30;"
            "  border-color: #bf715c;"
            "  color: #ffffff;"
            "}"
            "QPushButton#oscPrimaryBtn:hover:enabled {"
            "  background-color: #844a3a;"
            "}"
            "QPushButton#oscDangerBtn:hover:enabled {"
            "  background-color: #5a2626;"
            "  border-color: #c75b5b;"
            "  color: #ffffff;"
            "}"
        )

        def _lbl(text: str) -> QLabel:
            lb = QLabel(text)
            lb.setObjectName("oscFieldLabel")
            return lb

        # Card 1: Per-cue OSC settings (40% width, full matching height)
        self._osc_profiles: list[dict[str, Any]] = self._load_osc_profiles()
        self._osc_profile_by_id: dict[str, dict[str, Any]] = {
            str(p["id"]): p for p in self._osc_profiles if isinstance(p, dict) and p.get("id")
        }
        cue_box = QFrame()
        cue_box.setObjectName("oscCard")
        cue_box.setStyleSheet(card_style)
        cue_box.setMinimumHeight(250)
        cue_box.setMaximumHeight(380)
        cue_outer = QVBoxLayout(cue_box)
        cue_outer.setContentsMargins(16, 14, 16, 16)
        cue_outer.setSpacing(12)
        cue_title = QLabel("OSC Cue")
        cue_title.setObjectName("oscCardTitle")
        cue_outer.addWidget(cue_title)

        layout = QFormLayout()
        layout.setFieldGrowthPolicy(QFormLayout.ExpandingFieldsGrow)
        layout.setLabelAlignment(Qt.AlignRight | Qt.AlignVCenter)
        layout.setHorizontalSpacing(12)
        layout.setVerticalSpacing(10)
        self._syncing_osc = False
        self.o_patch_combo = QComboBox()
        self.o_template_combo = QComboBox()
        self.o_template_combo.setToolTip("Pick a common command template for the selected patch's console")
        self.o_addr_edit = QLineEdit("/cue/1/go")
        self.o_args_edit = QLineEdit()
        self.o_args_edit.setPlaceholderText('Optional args, e.g. 1, 0.5, "hello"')
        self.o_arg_preset_combo = QComboBox()
        self.o_arg_preset_combo.setToolTip("Quick value presets for the selected command")
        self.o_arg_preset_combo.setVisible(False)
        self.o_arg_preset_combo.activated.connect(self._on_o_arg_preset_picked)
        args_row = QHBoxLayout()
        args_row.setContentsMargins(0, 0, 0, 0)
        args_row.setSpacing(6)
        args_row.addWidget(self.o_args_edit, 1)
        args_row.addWidget(self.o_arg_preset_combo, 1)

        self._o_slider_mode: str = ""
        self.o_arg_slider_row = QWidget()
        self.o_arg_slider_row.setStyleSheet("background: transparent; border: none;")
        sl_l = QHBoxLayout(self.o_arg_slider_row)
        sl_l.setContentsMargins(0, 0, 0, 0)
        sl_l.setSpacing(8)
        self.o_arg_slider = QSlider(Qt.Horizontal)
        self.o_arg_slider.setToolTip("Drag to convert dB / % directly into the console's OSC argument value")
        self.o_arg_slider_lbl = QLabel("0 dB → 0.75")
        self.o_arg_slider_lbl.setObjectName("oscFieldLabel")
        self.o_arg_slider_lbl.setMinimumWidth(96)
        self.o_arg_slider.valueChanged.connect(self._on_o_arg_slider_changed)
        self.o_arg_slider.sliderReleased.connect(self._on_o_arg_slider_released)
        sl_l.addWidget(self.o_arg_slider, 1)
        sl_l.addWidget(self.o_arg_slider_lbl)
        self.o_arg_slider_row.setVisible(False)

        self.o_tpl_hint = QLabel("")
        self.o_tpl_hint.setWordWrap(True)
        self.o_tpl_hint.setStyleSheet("color: #9aa0a6; font-size: 13px; border: none; background: transparent;")
        self.o_tpl_hint.setVisible(False)

        layout.addRow(_lbl("OSC Patch:"), self.o_patch_combo)
        layout.addRow(_lbl("Template:"), self.o_template_combo)
        layout.addRow(_lbl("OSC Address:"), self.o_addr_edit)
        layout.addRow(_lbl("Arguments:"), args_row)
        layout.addRow("", self.o_arg_slider_row)
        layout.addRow("", self.o_tpl_hint)
        self.o_patch_combo.currentTextChanged.connect(self._on_o_patch_changed)
        self.o_template_combo.activated.connect(self._on_o_template_picked)
        self.o_addr_edit.editingFinished.connect(self._apply_osc_inspector)
        self.o_args_edit.editingFinished.connect(self._apply_osc_inspector)
        cue_outer.addLayout(layout)
        cue_outer.addStretch(1)
        self.osc_record_cue_btn = QPushButton("● Record New Cue")
        self.osc_record_cue_btn.setToolTip("Create a new OSC cue in the cue list using the current patch, address, and arguments")
        self.osc_record_cue_btn.setStyleSheet(
            "QPushButton { background-color: #B91C1C; color: #FFFFFF; border: 1px solid #FF3B30; "
            "border-radius: 5px; padding: 6px 12px; font-weight: 700; }"
            "QPushButton:hover { background-color: #DC2626; border-color: #FF6961; }"
            "QPushButton:pressed { background-color: #991B1B; }"
        )
        self.osc_record_cue_btn.clicked.connect(self._record_osc_cue)
        cue_outer.addWidget(self.osc_record_cue_btn)
        card_row.addWidget(cue_box, 2)

        # Card 2: Show-wide OSC destination patches (60% width, full matching height)
        patches_box = QFrame()
        patches_box.setObjectName("oscCard")
        patches_box.setStyleSheet(card_style)
        patches_box.setMinimumHeight(250)
        patches_box.setMaximumHeight(380)
        patches_outer = QVBoxLayout(patches_box)
        patches_outer.setContentsMargins(16, 14, 16, 16)
        patches_outer.setSpacing(12)
        patches_title = QLabel("OSC Patches")
        patches_title.setObjectName("oscCardTitle")
        patches_outer.addWidget(patches_title)

        osc_l = QHBoxLayout()
        osc_l.setSpacing(16)

        self.osc_patch_list = QListWidget()
        self.osc_patch_list.setMinimumWidth(220)
        self.osc_patch_list.currentItemChanged.connect(self._on_osc_patch_selected)
        osc_l.addWidget(self.osc_patch_list, 5)

        editor_col = QVBoxLayout()
        editor_col.setSpacing(12)
        osc_form = QFormLayout()
        osc_form.setFieldGrowthPolicy(QFormLayout.ExpandingFieldsGrow)
        osc_form.setLabelAlignment(Qt.AlignRight | Qt.AlignVCenter)
        osc_form.setHorizontalSpacing(12)
        osc_form.setVerticalSpacing(10)
        self.osc_p_preset_combo = QComboBox()
        self.osc_p_preset_combo.addItem("Select console preset…", "")
        last_cat = None
        for prof in self._osc_profiles:
            cat = str(prof.get("category") or "Other")
            if cat != last_cat:
                self.osc_p_preset_combo.addItem(f"— {cat} —", "__header__")
                hdr_idx = self.osc_p_preset_combo.count() - 1
                item = self.osc_p_preset_combo.model().item(hdr_idx)
                if item is not None:
                    item.setEnabled(False)
                last_cat = cat
            self.osc_p_preset_combo.addItem(
                f"{prof['name']} ({prof.get('default_port', 8000)})",
                str(prof["id"]),
            )
        self.osc_p_preset_combo.activated.connect(self._on_osc_preset_selected)
        self.osc_p_name = QLineEdit("Main")
        self.osc_p_name.setPlaceholderText("Enter patch name…")
        self.osc_p_host = QLineEdit("127.0.0.1")
        self.osc_p_port = QSpinBox()
        self.osc_p_port.setRange(1, 65535)
        self.osc_p_port.setValue(53000)
        osc_form.addRow(_lbl("Console:"), self.osc_p_preset_combo)
        osc_form.addRow(_lbl("Patch Name:"), self.osc_p_name)
        osc_form.addRow(_lbl("Host IP:"), self.osc_p_host)
        osc_form.addRow(_lbl("UDP Port:"), self.osc_p_port)
        editor_col.addLayout(osc_form)
        editor_col.addStretch(1)

        osc_btns = QHBoxLayout()
        osc_btns.setSpacing(8)
        self.osc_new_btn = QPushButton("New Patch")
        self.osc_new_btn.setToolTip("Clear fields to create a new OSC destination patch")
        self.osc_save_btn = QPushButton("Add Patch")
        self.osc_save_btn.setObjectName("oscPrimaryBtn")
        self.osc_rem_btn = QPushButton("Remove")
        self.osc_rem_btn.setObjectName("oscDangerBtn")
        self.osc_new_btn.clicked.connect(self._start_new_osc_patch)
        self.osc_save_btn.clicked.connect(self._add_osc_patch)
        self.osc_rem_btn.clicked.connect(self._remove_osc_patch)
        self.osc_p_name.textChanged.connect(self._update_osc_patch_buttons)
        osc_btns.addWidget(self.osc_new_btn, 1)
        osc_btns.addWidget(self.osc_save_btn, 1)
        osc_btns.addWidget(self.osc_rem_btn, 1)
        editor_col.addLayout(osc_btns)
        osc_l.addLayout(editor_col, 4)
        patches_outer.addLayout(osc_l, 1)

        for fw in (self.o_addr_edit, self.o_args_edit, self.osc_p_name, self.osc_p_host, self.osc_p_port, self.osc_p_port.lineEdit()):
            fw.installEventFilter(self)

        card_row.addWidget(patches_box, 3)
        outer_l.addLayout(card_row, 1)
        outer_l.addStretch(0)
        self._refresh_osc_patch_list()
        return w

    @staticmethod
    def _load_osc_profiles() -> list[dict[str, Any]]:
        path = Path(__file__).resolve().parent.parent / "core" / "osc_profiles.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            profiles = data.get("profiles") or []
            return [p for p in profiles if isinstance(p, dict) and p.get("id")]
        except (OSError, ValueError, TypeError):
            return []

    def _on_osc_preset_selected(self, idx: int) -> None:
        pid = str(self.osc_p_preset_combo.itemData(idx) or "")
        if not pid or pid == "__header__":
            return
        prof = self._osc_profile_by_id.get(pid)
        if not prof:
            return
        self.osc_p_preset_combo.setToolTip(str(prof.get("note") or ""))
        self.osc_p_port.setValue(int(prof.get("default_port", 8000)))
        if not self.osc_p_name.text().strip() or self.osc_patch_list.currentItem() is None:
            self.osc_p_name.setText(str(prof.get("name") or "Patch"))
        self._update_osc_patch_buttons()

    def _refresh_osc_templates(self) -> None:
        if not hasattr(self, "o_template_combo"):
            return
        patch_name = self.o_patch_combo.currentText()
        cfg = (self.engine.show.settings.osc_patches or {}).get(patch_name) or {}
        pid = str(cfg.get("profile_id") or "")
        prof = self._osc_profile_by_id.get(pid)
        self.o_template_combo.blockSignals(True)
        self.o_template_combo.clear()
        if prof:
            self.o_template_combo.addItem(f"{prof['name']} templates…", None)
            self.o_template_combo.setToolTip(str(prof.get("note") or ""))
            for tpl in prof.get("templates") or []:
                self.o_template_combo.addItem(str(tpl.get("label") or tpl.get("address")), tpl)
        else:
            self.o_template_combo.addItem("Select a Console in OSC Patches…", None)
            self.o_template_combo.setToolTip("Pick a Console preset in OSC Patches to see commands for that console")
            generic = self._osc_profile_by_id.get("generic")
            if generic:
                for tpl in generic.get("templates") or []:
                    self.o_template_combo.addItem(str(tpl.get("label") or tpl.get("address")), tpl)
        self.o_template_combo.blockSignals(False)

    def _sync_osc_template_from_address(self) -> None:
        if not hasattr(self, "o_template_combo"):
            return
        import re
        addr = self.o_addr_edit.text().strip()
        best_idx = 0
        best_tpl = None
        # 1. Exact match
        for i in range(self.o_template_combo.count()):
            tpl = self.o_template_combo.itemData(i)
            if isinstance(tpl, dict) and str(tpl.get("address") or "").strip() == addr:
                best_idx, best_tpl = i, tpl
                break
        # 2. Numeric-wildcard match (e.g. /ch/05/mix/fader matches /ch/01/mix/fader)
        if best_tpl is None and addr:
            for i in range(self.o_template_combo.count()):
                tpl = self.o_template_combo.itemData(i)
                if not isinstance(tpl, dict):
                    continue
                t_addr = str(tpl.get("address") or "").strip()
                if not t_addr or not re.search(r"\d+", t_addr):
                    continue
                pattern = "^" + re.sub(r"\d+", r"\\d+", re.escape(t_addr)) + "$"
                if re.match(pattern, addr):
                    best_idx, best_tpl = i, tpl
                    break
        self.o_template_combo.blockSignals(True)
        self.o_template_combo.setCurrentIndex(best_idx)
        self.o_template_combo.blockSignals(False)
        if isinstance(best_tpl, dict):
            tip = str(best_tpl.get("tip") or "").strip()
            self.o_tpl_hint.setText(tip)
            self.o_tpl_hint.setVisible(bool(tip))
            self.o_addr_edit.setToolTip(tip)
            self.o_args_edit.setToolTip(tip)
            self._populate_arg_presets(best_tpl.get("arg_presets"))
            self._configure_arg_slider(str(best_tpl.get("arg_slider") or ""))
        else:
            self.o_tpl_hint.setVisible(False)
            self.o_addr_edit.setToolTip("")
            self.o_args_edit.setToolTip("")
            self._populate_arg_presets(None)
            self._configure_arg_slider("")

    def _on_o_patch_changed(self, _text: str) -> None:
        self._refresh_osc_templates()
        self._sync_osc_template_from_address()
        self._apply_osc_inspector()

    def _record_osc_cue(self) -> None:
        if self.engine.show.settings.show_locked:
            self.show_lock_toast()
            return
        patch = self.o_patch_combo.currentText() or "Main"
        addr = self.o_addr_edit.text().strip() or "/"
        args = self.o_args_edit.text().strip()
        tpl = self.o_template_combo.currentData()
        tpl_label = str(tpl.get("label") or "").strip() if isinstance(tpl, dict) else ""
        self._add_cue("osc")
        new_cue = self._selected_cue()
        if isinstance(new_cue, OscCue):
            new_cue.osc_patch = patch
            new_cue.osc_address = addr
            new_cue.osc_args = args
            if tpl_label:
                new_cue.name = self.engine.show.unique_cue_name(tpl_label)
            self.cue_model.refresh_cue(new_cue.id)
            self._sync_inspector_to_cue(new_cue)

    def _on_o_template_picked(self, idx: int) -> None:
        tpl = self.o_template_combo.itemData(idx)
        if not isinstance(tpl, dict):
            self.o_arg_preset_combo.setVisible(False)
            self._configure_arg_slider("")
            self.o_tpl_hint.setVisible(False)
            return
        self.o_addr_edit.setText(str(tpl.get("address") or "/"))
        self.o_args_edit.setText(str(tpl.get("args") or ""))
        tip = str(tpl.get("tip") or "").strip()
        self.o_tpl_hint.setText(tip)
        self.o_tpl_hint.setVisible(bool(tip))
        self.o_addr_edit.setToolTip(tip)
        self.o_args_edit.setToolTip(tip)
        self._populate_arg_presets(tpl.get("arg_presets"))
        self._configure_arg_slider(str(tpl.get("arg_slider") or ""))
        self._apply_osc_inspector()

    @staticmethod
    def _x32_db_to_float(db: float) -> float:
        """Official Behringer X32 / M32 piecewise fader curve: dB [-90..+10] -> [0.0..1.0]."""
        if db <= -90.0:
            return 0.0
        if db >= 10.0:
            return 1.0
        if db >= -10.0:
            return (db + 30.0) / 40.0
        if db >= -30.0:
            return (db + 50.0) / 80.0
        if db >= -60.0:
            return (db + 70.0) / 160.0
        return (db + 90.0) / 480.0

    @staticmethod
    def _x32_float_to_db(val: float) -> float:
        f = max(0.0, min(1.0, float(val)))
        if f >= 0.5:
            return f * 40.0 - 30.0
        if f >= 0.25:
            return f * 80.0 - 50.0
        if f >= 0.0625:
            return f * 160.0 - 70.0
        return f * 480.0 - 90.0

    def _configure_arg_slider(self, mode: str) -> None:
        if not hasattr(self, "o_arg_slider_row"):
            return
        self._o_slider_mode = mode
        if not mode:
            self.o_arg_slider_row.setVisible(False)
            return
        try:
            cur_val = float(self.o_args_edit.text().strip() or "0")
        except ValueError:
            cur_val = 0.75 if mode == "x32_fader" else 0.0
        self.o_arg_slider.blockSignals(True)
        if mode == "x32_fader":
            self.o_arg_slider.setRange(-90, 10)
            self.o_arg_slider.setValue(int(round(self._x32_float_to_db(cur_val))))
        elif mode == "db":
            self.o_arg_slider.setRange(-90, 10)
            self.o_arg_slider.setValue(int(round(max(-90.0, min(10.0, cur_val)))))
        elif mode == "unit":
            self.o_arg_slider.setRange(0, 100)
            self.o_arg_slider.setValue(int(round(max(0.0, min(1.0, cur_val)) * 100)))
        elif mode == "pct100":
            self.o_arg_slider.setRange(0, 100)
            self.o_arg_slider.setValue(int(round(max(0.0, min(100.0, cur_val)))))
        else:
            self.o_arg_slider.blockSignals(False)
            self.o_arg_slider_row.setVisible(False)
            return
        self.o_arg_slider.blockSignals(False)
        self.o_arg_slider_row.setVisible(True)
        self._update_o_arg_slider_label(self.o_arg_slider.value())

    def _update_o_arg_slider_label(self, raw: int) -> str:
        mode = self._o_slider_mode
        if mode == "x32_fader":
            out = self._x32_db_to_float(float(raw))
            out_str = f"{out:.4f}".rstrip("0").rstrip(".") or "0"
            db_str = "-∞" if raw <= -90 else f"{raw:+d} dB"
            self.o_arg_slider_lbl.setText(f"{db_str} → {out_str}")
            return out_str
        if mode == "db":
            out_str = "-144.0" if raw <= -90 else f"{float(raw):.1f}"
            db_str = "-∞" if raw <= -90 else f"{raw:+d} dB"
            self.o_arg_slider_lbl.setText(f"{db_str} → {out_str}")
            return out_str
        if mode == "unit":
            out_str = f"{raw / 100.0:.2f}"
            self.o_arg_slider_lbl.setText(f"{raw}% → {out_str}")
            return out_str
        if mode == "pct100":
            out_str = str(raw)
            self.o_arg_slider_lbl.setText(f"{raw}% → {out_str}")
            return out_str
        return ""

    def _on_o_arg_slider_changed(self, raw: int) -> None:
        out_str = self._update_o_arg_slider_label(raw)
        if not out_str:
            return
        self.o_args_edit.setText(out_str)
        if self.o_arg_slider.isSliderDown():
            # Live preview on the cue while dragging; push a single undo step on release
            cue = self._selected_cue()
            if isinstance(cue, OscCue) and not self.engine.show.settings.show_locked:
                cue.osc_args = out_str
                self.cue_model.refresh_cue(cue.id)
            return
        self._apply_osc_inspector()

    def _on_o_arg_slider_released(self) -> None:
        self._apply_osc_inspector()

    def _populate_arg_presets(self, presets: Any) -> None:
        if not hasattr(self, "o_arg_preset_combo"):
            return
        self.o_arg_preset_combo.blockSignals(True)
        self.o_arg_preset_combo.clear()
        if isinstance(presets, list) and presets:
            self.o_arg_preset_combo.addItem("Preset value…", None)
            for pair in presets:
                if isinstance(pair, list) and len(pair) == 2:
                    self.o_arg_preset_combo.addItem(str(pair[0]), str(pair[1]))
            self.o_arg_preset_combo.setVisible(True)
        else:
            self.o_arg_preset_combo.setVisible(False)
        self.o_arg_preset_combo.blockSignals(False)

    def _on_o_arg_preset_picked(self, idx: int) -> None:
        val = self.o_arg_preset_combo.itemData(idx)
        if val is None:
            return
        self.o_args_edit.setText(str(val))
        self._apply_osc_inspector()

    def _update_osc_patch_buttons(self) -> None:
        patches = self.engine.show.settings.osc_patches or {}
        name = self.osc_p_name.text().strip()
        if hasattr(self, "osc_save_btn"):
            self.osc_save_btn.setText("Update Patch" if name and name in patches else "Add Patch")
        if hasattr(self, "osc_rem_btn"):
            self.osc_rem_btn.setEnabled(self.osc_patch_list.currentItem() is not None)

    def _start_new_osc_patch(self) -> None:
        self.osc_patch_list.clearSelection()
        self.osc_patch_list.setCurrentRow(-1)
        self.osc_p_preset_combo.setCurrentIndex(0)
        self.osc_p_preset_combo.setToolTip("")
        self.osc_p_name.clear()
        self.osc_p_host.setText("127.0.0.1")
        self.osc_p_port.setValue(53000)
        self.osc_p_name.setFocus()
        self._update_osc_patch_buttons()

    def _on_osc_patch_selected(self, item: QListWidgetItem | None, _prev=None) -> None:
        if item is None:
            self._update_osc_patch_buttons()
            return
        name = item.data(Qt.UserRole)
        cfg = (self.engine.show.settings.osc_patches or {}).get(name)
        if cfg is not None:
            self.osc_p_name.setText(str(name))
            self.osc_p_host.setText(str(cfg.get("host", "127.0.0.1")))
            self.osc_p_port.setValue(int(cfg.get("port", 53000)))
            pid = str(cfg.get("profile_id") or "")
            p_idx = self.osc_p_preset_combo.findData(pid) if pid else 0
            self.osc_p_preset_combo.setCurrentIndex(max(0, p_idx))
            prof = self._osc_profile_by_id.get(pid)
            self.osc_p_preset_combo.setToolTip(str(prof.get("note") or "") if prof else "")
        self._update_osc_patch_buttons()

    def _refresh_osc_patch_list(self) -> None:
        cur_sel = None
        if self.osc_patch_list.currentItem() is not None:
            cur_sel = self.osc_patch_list.currentItem().data(Qt.UserRole)
        self.osc_patch_list.clear()
        patches = self.engine.show.settings.osc_patches or {}
        sel_row = -1
        for idx, (name, cfg) in enumerate(patches.items()):
            item = QListWidgetItem(f"{name}  →  {cfg.get('host', '127.0.0.1')}:{cfg.get('port', 53000)}")
            item.setData(Qt.UserRole, name)
            self.osc_patch_list.addItem(item)
            if name == cur_sel:
                sel_row = idx
        if sel_row >= 0:
            self.osc_patch_list.blockSignals(True)
            self.osc_patch_list.setCurrentRow(sel_row)
            self.osc_patch_list.blockSignals(False)
        prev_sync = getattr(self, "_syncing_osc", False)
        self._syncing_osc = True
        try:
            cur = self.o_patch_combo.currentText()
            names = list((patches or {"Main": {}}).keys())
            self.o_patch_combo.clear()
            self.o_patch_combo.addItems(names)
            if cur in names:
                self.o_patch_combo.setCurrentText(cur)
        finally:
            self._syncing_osc = prev_sync
        self._refresh_osc_templates()
        self._update_osc_patch_buttons()

    def _add_osc_patch(self) -> None:
        if self.engine.show.settings.show_locked:
            self.show_lock_toast()
            return
        name = self.osc_p_name.text().strip() or "Patch"
        if self.engine.show.settings.osc_patches is None:
            self.engine.show.settings.osc_patches = {}
        pid = str(self.osc_p_preset_combo.currentData() or "")
        entry: dict[str, Any] = {
            "host": self.osc_p_host.text().strip() or "127.0.0.1",
            "port": self.osc_p_port.value(),
        }
        if pid and pid != "__header__":
            entry["profile_id"] = pid
        self.engine.show.settings.osc_patches[name] = entry
        self._refresh_osc_patch_list()
        self._schedule_preflight()

    def _remove_osc_patch(self) -> None:
        if self.engine.show.settings.show_locked:
            self.show_lock_toast()
            return
        item = self.osc_patch_list.currentItem()
        if item is not None:
            name = item.data(Qt.UserRole)
            (self.engine.show.settings.osc_patches or {}).pop(name, None)
            self._refresh_osc_patch_list()
            self._schedule_preflight()

    def _apply_osc_inspector(self) -> None:
        if getattr(self, "_syncing_osc", False):
            return
        cue = self._selected_cue()
        if not isinstance(cue, OscCue):
            return
        if self.engine.show.settings.show_locked:
            self.show_lock_toast()
            self._sync_inspector_to_cue(cue)
            return
        self._syncing_osc = True
        try:
            if cue.id not in self._cue_snapshots:
                self._cue_snapshots[cue.id] = copy.deepcopy(cue)
            cue.osc_patch = self.o_patch_combo.currentText() or "Main"
            cue.osc_address = self.o_addr_edit.text().strip() or "/"
            cue.osc_args = self.o_args_edit.text().strip()
            self.cue_model.refresh_cue(cue.id)
            self._commit_cue_inspector_undo(cue, "Edit OSC Cue")
        finally:
            self._syncing_osc = False

    def _build_basics_tab(self) -> QWidget:
        w = QWidget()
        outer_l = QVBoxLayout(w)
        outer_l.setContentsMargins(12, 12, 12, 12)
        outer_l.setSpacing(0)

        card_row = QHBoxLayout()
        card_row.setSpacing(14)
        card_style = (
            "QFrame#basicsCard {"
            "  background-color: #1c1e21;"
            "  border: 1px solid #35383d;"
            "  border-radius: 8px;"
            "}"
            "QLabel#basicsCardTitle {"
            "  color: #f1f3f4;"
            "  font-weight: 700;"
            "  font-size: 14px;"
            "  border: none;"
            "  border-bottom: 1px solid #2f3237;"
            "  padding-bottom: 6px;"
            "  background: transparent;"
            "}"
            "QLabel#basicsFieldLabel {"
            "  color: #b0b7c0;"
            "  font-size: 13px;"
            "  font-weight: 500;"
            "  border: none;"
            "  background: transparent;"
            "}"
            "QLineEdit, QComboBox, QSpinBox {"
            "  background-color: #121417;"
            "  border: 1px solid #3a3e44;"
            "  border-radius: 5px;"
            "  color: #f1f3f4;"
            "  font-size: 13px;"
            "  padding: 4px 8px;"
            "  min-height: 22px;"
            "}"
            "QLineEdit:focus, QComboBox:focus, QSpinBox:focus {"
            "  border: 1px solid #4da3ff;"
            "}"
        )

        def _lbl(text: str) -> QLabel:
            lb = QLabel(text)
            lb.setObjectName("basicsFieldLabel")
            return lb

        self._syncing_basics = False
        self.b_armed = make_toggle_button("Armed (Enable cue playback)")
        self.b_armed.toggled.connect(self._on_basics_armed_toggled)
        self.b_number = QLineEdit()
        self.b_name = QLineEdit()
        self.b_notes = QLineEdit()
        self.b_pre_wait = QSpinBox()
        self.b_pre_wait.setRange(0, 3600000)
        self.b_pre_wait.setSuffix(" ms")
        self.b_dur = QLineEdit("00:00:000")
        self.b_dur.setPlaceholderText("MM:SS:MS")
        self.b_dur.setToolTip("Duration in MM:SS:MS (e.g. 01:23:450)")
        self.b_post_wait = QSpinBox()
        self.b_post_wait.setRange(0, 3600000)
        self.b_post_wait.setSuffix(" ms")
        self.b_follow = QComboBox()
        self.b_follow.addItems(["none", "auto_continue", "auto_follow"])
        self.b_hotkey = HotkeyEdit()
        self.b_hotkey.setToolTip("Press a single key, F-key, special key (e.g. Home), or combo (e.g. Ctrl+1). App shortcuts are reserved.")
        self.b_osc = QLineEdit()
        self.b_osc.setPlaceholderText("/cue/1/start")
        self.b_target = QComboBox()
        self.b_skip = make_toggle_button("Skip automatically when disarmed")
        self.b_stop_target_btn = make_toggle_button("Stop Target When Fade Completes")
        self.b_stop_target_btn.setVisible(False)

        self.b_multi_lbl = QLabel("")
        self.b_multi_lbl.setStyleSheet("color: #8ab4f8; font-size: 12px; font-weight: 600; border: none; background: transparent;")
        self.b_multi_lbl.setVisible(False)

        # Row background color swatches + Custom + Clear (applies to all selected cues)
        row_col_bar = QWidget()
        row_col_bar.setStyleSheet("background: transparent; border: none;")
        row_col_l = QHBoxLayout(row_col_bar)
        row_col_l.setContentsMargins(0, 0, 0, 0)
        row_col_l.setSpacing(4)
        for cname, chex in (
            ("Red", "#9e2a2b"),
            ("Orange", "#c86d1f"),
            ("Yellow", "#b59410"),
            ("Green", "#2a7b4c"),
            ("Teal", "#1d7a85"),
            ("Blue", "#28589c"),
            ("Purple", "#6a3d9a"),
            ("Pink", "#9c3b6e"),
        ):
            sw = QPushButton()
            sw.setFixedSize(22, 22)
            sw.setToolTip(f"Set row color: {cname} (applies to all selected cues)")
            sw.setCursor(Qt.PointingHandCursor)
            sw.setStyleSheet(
                f"QPushButton {{ background-color: {chex}; border: 1px solid #555; border-radius: 4px; padding: 0; }}"
                f"QPushButton:hover {{ border: 2px solid #ffffff; }}"
            )
            sw.clicked.connect(lambda _c=False, hx=chex: self._apply_row_color_to_selected(hx))
            row_col_l.addWidget(sw)
        custom_col_btn = QPushButton("Custom…")
        custom_col_btn.setToolTip("Pick a custom row background color for all selected cues")
        custom_col_btn.clicked.connect(self._pick_custom_row_color)
        clear_col_btn = QPushButton("Clear")
        clear_col_btn.setToolTip("Clear row background color on all selected cues")
        clear_col_btn.clicked.connect(lambda: self._apply_row_color_to_selected(None))
        row_col_l.addWidget(custom_col_btn)
        row_col_l.addWidget(clear_col_btn)
        row_col_l.addStretch(1)

        # Left Card: Single-cue identity & triggers
        left_box = QFrame()
        left_box.setObjectName("basicsCard")
        left_box.setStyleSheet(card_style)
        left_outer = QVBoxLayout(left_box)
        left_outer.setContentsMargins(16, 14, 16, 14)
        left_outer.setSpacing(10)
        left_title = QLabel("Cue Details")
        left_title.setObjectName("basicsCardTitle")
        left_outer.addWidget(left_title)
        left_form = QFormLayout()
        left_form.setFieldGrowthPolicy(QFormLayout.ExpandingFieldsGrow)
        left_form.setLabelAlignment(Qt.AlignRight | Qt.AlignVCenter)
        left_form.setHorizontalSpacing(12)
        left_form.setVerticalSpacing(8)
        left_form.addRow(_lbl("Cue #:"), self.b_number)
        left_form.addRow(_lbl("Cue Name:"), self.b_name)
        left_form.addRow(_lbl("SM Notes:"), self.b_notes)
        left_form.addRow(_lbl("Hotkey:"), self.b_hotkey)
        left_form.addRow(_lbl("OSC Trigger:"), self.b_osc)
        left_form.addRow(_lbl("Target Cue:"), self.b_target)
        left_outer.addLayout(left_form)
        left_outer.addStretch(1)

        # Right Card: Multi-select editable timing, status & row coloring
        right_box = QFrame()
        right_box.setObjectName("basicsCard")
        right_box.setStyleSheet(card_style)
        right_outer = QVBoxLayout(right_box)
        right_outer.setContentsMargins(16, 14, 16, 14)
        right_outer.setSpacing(10)
        right_title = QLabel("Timing, Playback & Color  (Multi-Select)")
        right_title.setObjectName("basicsCardTitle")
        right_outer.addWidget(right_title)
        right_outer.addWidget(self.b_multi_lbl)
        right_form = QFormLayout()
        right_form.setFieldGrowthPolicy(QFormLayout.ExpandingFieldsGrow)
        right_form.setLabelAlignment(Qt.AlignRight | Qt.AlignVCenter)
        right_form.setHorizontalSpacing(12)
        right_form.setVerticalSpacing(8)
        status_row = QHBoxLayout()
        status_row.setContentsMargins(0, 0, 0, 0)
        status_row.setSpacing(6)
        status_row.addWidget(self.b_armed)
        status_row.addWidget(self.b_skip)
        status_row.addStretch(1)
        right_form.addRow(_lbl("Status:"), status_row)
        right_form.addRow(_lbl("Row Color:"), row_col_bar)
        right_form.addRow(_lbl("Pre-Wait:"), self.b_pre_wait)
        right_form.addRow(_lbl("Duration:"), self.b_dur)
        right_form.addRow(_lbl("Post-Wait:"), self.b_post_wait)
        right_form.addRow(_lbl("Follow Mode:"), self.b_follow)
        right_form.addRow("", self.b_stop_target_btn)
        right_outer.addLayout(right_form)

        apply_btn = QPushButton("Apply Basics")
        apply_btn.clicked.connect(lambda: self._apply_basics_to_selected(keep_focus=False, field=None))
        right_outer.addWidget(apply_btn)
        right_outer.addStretch(1)

        card_row.addWidget(left_box, 1)
        card_row.addWidget(right_box, 1)
        outer_l.addLayout(card_row, 1)

        for le, fld in (
            (self.b_number, "number"),
            (self.b_name, "name"),
            (self.b_notes, "notes"),
            (self.b_dur, "duration_ms"),
            (self.b_hotkey, "hotkey"),
            (self.b_osc, "osc_trigger"),
        ):
            le.editingFinished.connect(lambda f=fld: self._apply_basics_to_selected(keep_focus=True, field=f))
        self.b_pre_wait.valueChanged.connect(lambda _v: self._apply_basics_to_selected(keep_focus=True, field="pre_wait_ms"))
        self.b_post_wait.valueChanged.connect(lambda _v: self._apply_basics_to_selected(keep_focus=True, field="post_wait_ms"))
        self.b_follow.currentTextChanged.connect(lambda _t: self._apply_basics_to_selected(keep_focus=True, field="follow_mode"))
        self.b_target.currentIndexChanged.connect(lambda _i: self._apply_basics_to_selected(keep_focus=True, field="target_cue_id"))
        self.b_skip.toggled.connect(lambda _c: self._apply_basics_to_selected(keep_focus=True, field="skip_if_disarmed"))
        self.b_stop_target_btn.toggled.connect(lambda _c: self._apply_basics_to_selected(keep_focus=True, field="stop_target_when_done"))
        return w

    def _setup_shortcuts(self) -> None:
        esc = QShortcut(QKeySequence(Qt.Key_Escape), self)
        esc.setContext(Qt.ApplicationShortcut)
        esc.activated.connect(self._on_escape_pressed)

        QShortcut(QKeySequence("Ctrl+L"), self, activated=lambda: self.lock_btn.toggle())
        save_sc = QShortcut(QKeySequence("Ctrl+S"), self, activated=self.save_current_show)
        save_sc.setContext(Qt.ApplicationShortcut)
        if sys.platform == "darwin":
            ctrl_save_sc = QShortcut(QKeySequence("Meta+S"), self, activated=self.save_current_show)
            ctrl_save_sc.setContext(Qt.ApplicationShortcut)
        QShortcut(QKeySequence("Ctrl+Z"), self, activated=self.undo_stack.undo)
        QShortcut(QKeySequence("Ctrl+Y"), self, activated=self.undo_stack.redo)
        QShortcut(QKeySequence("Ctrl+G"), self, activated=lambda: self._group_selected_cues(GroupMode.TIMELINE.value))
        QShortcut(QKeySequence("Ctrl+C"), self, activated=self._copy_selected_cues)
        QShortcut(QKeySequence("Ctrl+V"), self, activated=self._paste_copied_cues)
        QShortcut(QKeySequence("Ctrl+F"), self, activated=self._jump_to_cue_dialog)
        QShortcut(QKeySequence("Ctrl+B"), self, activated=self._toggle_blackout)
        stage_sc = QShortcut(QKeySequence("Ctrl+O"), self, activated=lambda: self._toggle_stage_output(not (self.stage_window is not None and self.stage_window.isVisible())))
        stage_sc.setContext(Qt.ApplicationShortcut)
        f11_sc = QShortcut(QKeySequence(Qt.Key_F11), self, activated=lambda: self._toggle_stage_output(not (self.stage_window is not None and self.stage_window.isVisible())))
        f11_sc.setContext(Qt.ApplicationShortcut)
        cancel_panic_sc = QShortcut(QKeySequence("`"), self, activated=self._cancel_panic)
        cancel_panic_sc.setContext(Qt.ApplicationShortcut)

        for key_seq, handler in (
            (Qt.Key_Space, self._trigger_go),
            ("L", self._load_selected),
            ("S", self._stop_selected),
            ("P", self._pause_selected),
            ("V", self._preview_selected),
            ("C", self._cycle_follow_selected),
            ("G", self._jump_to_cue_dialog),
            (Qt.Key_Delete, self._delete_selected),
            (Qt.Key_Backspace, self._delete_selected),
        ):
            sc = QShortcut(QKeySequence(key_seq), self)
            sc.setContext(Qt.ApplicationShortcut)
            sc.activated.connect(lambda fn=handler: self._run_if_armed(fn))

        QShortcut(QKeySequence("Alt+Up"), self.cue_table, activated=lambda: self._nudge_selected_row(-1))
        QShortcut(QKeySequence("Alt+Down"), self.cue_table, activated=lambda: self._nudge_selected_row(1))

    def _bind_show_to_ui(self) -> None:
        if getattr(self, "_settings_dlg", None) is not None:
            self._settings_dlg.close()
            self._settings_dlg = None
        if hasattr(self, "undo_stack"):
            self.undo_stack.clear()
        root = self._show_path.parent if self._show_path else None
        self.cue_model.refresh_all()
        if hasattr(self, "joystick"):
            self.joystick.configure_from_show(self.engine.show)
            self._update_joystick_status_indicator()
        self.audio_inspector.bind_show(self.engine.show, project_root=root)
        self.surface_editor.bind_show(self.engine.show, project_root=root)
        self.light_inspector.bind_show(self.engine.show)
        self.specials_inspector.bind_show(self.engine.show)
        self.group_inspector.bind_show(self.engine.show)
        self.cards_inspector.bind_show(self.engine.show)
        if hasattr(self, "remote_access_inspector"):
            self.remote_access_inspector.set_web_remote(getattr(self, "web_remote", None))
            self.remote_access_inspector.bind_show(self.engine.show)
        wr_port = int(getattr(self.engine.show.settings, "web_remote_port", 7777) or 7777)
        if hasattr(self, "web_remote_port_spin") and self.web_remote_port_spin.value() != wr_port:
            self.web_remote_port_spin.blockSignals(True)
            self.web_remote_port_spin.setValue(wr_port)
            self.web_remote_port_spin.blockSignals(False)
            self._restart_web_remote(wr_port)
        self.lock_btn.setChecked(self.engine.show.settings.show_locked)
        self.auto_num_chk.setChecked(self.engine.show.settings.auto_number_cues)
        self._set_show_locked(self.engine.show.settings.show_locked)
        self._update_window_title()
        if self.stage_window is not None:
            self.stage_window.set_show(self.engine.show)
        if self.audition_stage_window is not None:
            self.audition_stage_window.set_show(self.engine.show)
        if self.engine.show.cues:
            self.cue_table.selectRow(0)
            self._sync_inspector_to_cue(self.engine.show.cues[0])
        self._patch_snapshot = self._capture_patch_snapshot()
        self._cue_snapshots = {c.id: copy.deepcopy(c) for c in self.engine.show.cues}
        self._cards_snapshot = copy.deepcopy(self.engine.show.cards_grid)
        self._saved_snapshot = self._serialize_show_snapshot()
        self.engine.preload_hotkey_cues()
        self._schedule_preflight()
        self.cue_table.setFocus(Qt.OtherFocusReason)

    def _selected_cues(self) -> list[BaseCue]:
        sm = self.cue_table.selectionModel()
        out: list[BaseCue] = []
        if sm is not None:
            for idx in sorted(sm.selectedRows(), key=lambda i: i.row()):
                c = self.cue_model.cue_at(idx.row())
                if c is not None:
                    out.append(c)
        if not out:
            cur = self._selected_cue()
            if cur is not None:
                out.append(cur)
        return out

    def _commit_multi_cue_undo(
        self,
        before_map: dict[str, BaseCue],
        after_map: dict[str, BaseCue],
        label: str = "Edit Selected Cues",
    ) -> None:
        if self._restoring_undo or before_map == after_map:
            return
        win = self

        class _MultiCueSnapshotCommand(QUndoCommand):
            def __init__(self) -> None:
                super().__init__(label)
                self._skip_first = True

            def _apply(self, snap_map: dict[str, BaseCue]) -> None:
                win._restoring_undo = True
                try:
                    show = win.engine.show
                    for cid, snap in snap_map.items():
                        idx = show.cue_index(cid)
                        if idx >= 0:
                            show.cues[idx] = copy.deepcopy(snap)
                            win._cue_snapshots[cid] = copy.deepcopy(snap)
                            win.cue_model.refresh_cue(cid)
                    win.cue_table.viewport().update()
                    sel = win._selected_cue()
                    if sel is not None:
                        win._sync_inspector_to_cue(sel)
                    win._schedule_preflight()
                finally:
                    win._restoring_undo = False

            def undo(self) -> None:
                self._apply(before_map)

            def redo(self) -> None:
                if self._skip_first:
                    self._skip_first = False
                    return
                self._apply(after_map)

        for cid, snap in after_map.items():
            self._cue_snapshots[cid] = copy.deepcopy(snap)
        self.undo_stack.push(_MultiCueSnapshotCommand())

    def _apply_row_color_to_selected(self, hex_color: str | None) -> None:
        if self.engine.show.settings.show_locked:
            self.show_lock_toast()
            return
        targets = self._selected_cues()
        if not targets:
            return
        before_map = {c.id: copy.deepcopy(c) for c in targets}
        for c in targets:
            c.row_color = hex_color
            self.cue_model.refresh_cue(c.id)
        after_map = {c.id: copy.deepcopy(c) for c in targets}
        self._commit_multi_cue_undo(before_map, after_map, "Change Row Color")
        self.cue_table.viewport().update()
        self._schedule_preflight()

    def _pick_custom_row_color(self) -> None:
        targets = self._selected_cues()
        if not targets:
            return
        cur = str(getattr(targets[0], "row_color", None) or "#28589c")
        col = QColorDialog.getColor(QColor(cur), self, "Select Row Background Color")
        if col.isValid():
            self._apply_row_color_to_selected(col.name())

    def _selected_cue(self) -> BaseCue | None:
        idx = self.cue_table.currentIndex()
        if idx.isValid():
            return self.cue_model.cue_at(idx.row())
        return self.engine.show.get_cue(self.engine.standby_cue_id)

    def _on_table_clicked(self, index) -> None:
        if index.isValid():
            cue = self.cue_model.cue_at(index.row())
            if cue is not None:
                self.engine.set_standby(cue.id)
                self._sync_inspector_to_cue(cue)

    def _on_table_row_changed(self, current, _previous) -> None:
        cue = self.cue_model.cue_at(current.row()) if current.isValid() else None
        if cue is not None:
            self.engine.set_standby(cue.id)
            self._sync_inspector_to_cue(cue)

    def _sync_inspector_to_cue(self, cue: BaseCue) -> None:
        if not self._restoring_undo:
            self._cue_snapshots[cue.id] = copy.deepcopy(cue)
            self._patch_snapshot = self._capture_patch_snapshot()
        self._syncing_basics = True
        try:
            self.b_armed.setChecked(bool(cue.armed))
            self.b_number.setText(cue.number)
            self.b_name.setText(cue.name)
            self.b_notes.setText(cue.notes)
            self.b_pre_wait.setValue(cue.pre_wait_ms)
            self.b_dur.setText(format_mm_ss_ms(cue.duration_ms))
            self.b_post_wait.setValue(cue.post_wait_ms)
            self.b_follow.setCurrentText(cue.follow_mode)
            self.b_hotkey.setText(cue.hotkey or "")
            self.b_osc.setText(cue.osc_trigger or "")
            self.b_skip.setChecked(cue.skip_if_disarmed)

            self.b_target.clear()
            self.b_target.addItem("(None)", None)
            for c in self.engine.show.cues:
                if c.id != cue.id:
                    self.b_target.addItem(f"{c.number}: {c.name}", c.id)
            t_idx = self.b_target.findData(cue.target_cue_id)
            self.b_target.setCurrentIndex(max(0, t_idx))
            sel_cues = self._selected_cues()
            has_fade = any(isinstance(c, FadeCue) for c in sel_cues)
            self.b_stop_target_btn.setVisible(has_fade)
            if isinstance(cue, FadeCue):
                self.b_stop_target_btn.setChecked(bool(cue.stop_target_when_done))
            elif has_fade:
                first_fade = next(c for c in sel_cues if isinstance(c, FadeCue))
                self.b_stop_target_btn.setChecked(bool(first_fade.stop_target_when_done))
            if hasattr(self, "b_multi_lbl"):
                if len(sel_cues) > 1:
                    self.b_multi_lbl.setText(
                        f"Editing {len(sel_cues)} selected cues (Row Color, Armed, Skip, Pre/Dur/Post, Follow, Stop Target)"
                    )
                    self.b_multi_lbl.setVisible(True)
                else:
                    self.b_multi_lbl.setVisible(False)
        finally:
            self._syncing_basics = False

        self.audio_inspector.bind_cue(cue if isinstance(cue, (AudioCue, VideoCue)) else None)
        self.surface_editor.bind_cue(cue if isinstance(cue, (VideoCue, ImageCue, TextCue)) else None)
        self.light_inspector.bind_cue(cue if isinstance(cue, (LightCue, ChaseCue)) else None)
        self.group_inspector.bind_cue(
            cue if isinstance(cue, GroupCue) else self.engine.show.parent_group_of(cue.id)
        )

        if isinstance(cue, AudioCue):
            self.inspector_tabs.setCurrentWidget(self.audio_inspector)
        elif isinstance(cue, (VideoCue, ImageCue, TextCue)):
            self.inspector_tabs.setCurrentWidget(self.surface_editor)
        elif isinstance(cue, (LightCue, ChaseCue)):
            self.inspector_tabs.setCurrentWidget(self.light_inspector)
        elif isinstance(cue, GroupCue):
            self.inspector_tabs.setCurrentWidget(self.group_inspector)
        elif isinstance(cue, FadeCue):
            self._bind_fade_cue_targets(cue, switch_tab=True)
        elif isinstance(cue, OscCue):
            self._syncing_osc = True
            try:
                self._refresh_osc_patch_list()
                patches = list((self.engine.show.settings.osc_patches or {"Main": {}}).keys())
                if cue.osc_patch in patches:
                    self.o_patch_combo.setCurrentText(cue.osc_patch)
                self._refresh_osc_templates()
                self.o_addr_edit.setText(cue.osc_address)
                self.o_args_edit.setText(cue.osc_args)
                self._sync_osc_template_from_address()
            finally:
                self._syncing_osc = False
            self.inspector_tabs.setCurrentWidget(self.osc_inspector)

    @staticmethod
    def _parse_mm_ss_ms(text: str) -> int | None:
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

    def _on_basics_armed_toggled(self, checked: bool) -> None:
        if getattr(self, "_syncing_basics", False):
            return
        targets = self._selected_cues()
        if not targets:
            return
        if self.engine.show.settings.show_locked:
            self.b_armed.blockSignals(True)
            self.b_armed.setChecked(bool(targets[0].armed))
            self.b_armed.blockSignals(False)
            self.show_lock_toast()
            return
        before_map = {c.id: copy.deepcopy(c) for c in targets}
        for c in targets:
            c.armed = bool(checked)
            self.cue_model.refresh_cue(c.id)
        after_map = {c.id: copy.deepcopy(c) for c in targets}
        self._commit_multi_cue_undo(before_map, after_map, "Toggle Armed")

    def _apply_basics_to_selected(self, keep_focus: bool = False, field: str | None = None) -> None:
        if getattr(self, "_syncing_basics", False):
            return
        targets = self._selected_cues()
        cue = self._selected_cue()
        if cue is None or not targets:
            return
        if self.engine.show.settings.show_locked:
            self.show_lock_toast()
            self._sync_inspector_to_cue(cue)
            return

        # Multi-select editing: apply shared fields only (never overwrite unique fields like # / name / hotkey)
        if len(targets) > 1:
            before_map = {c.id: copy.deepcopy(c) for c in targets}
            parsed_dur = self._parse_mm_ss_ms(self.b_dur.text()) if field in (None, "duration_ms") else None
            for c in targets:
                if field in (None, "armed"):
                    c.armed = self.b_armed.isChecked()
                if field in (None, "skip_if_disarmed"):
                    c.skip_if_disarmed = self.b_skip.isChecked()
                if field in (None, "pre_wait_ms"):
                    c.pre_wait_ms = self.b_pre_wait.value()
                if field in (None, "duration_ms") and parsed_dur is not None:
                    c.duration_ms = parsed_dur
                    if isinstance(c, FadeCue):
                        c.fade_duration_ms = parsed_dur
                if field in (None, "post_wait_ms"):
                    c.post_wait_ms = self.b_post_wait.value()
                if field in (None, "follow_mode"):
                    c.follow_mode = self.b_follow.currentText()
                if field in (None, "stop_target_when_done") and isinstance(c, FadeCue):
                    c.stop_target_when_done = self.b_stop_target_btn.isChecked()
                self.cue_model.refresh_cue(c.id)
            after_map = {c.id: copy.deepcopy(c) for c in targets}
            self._commit_multi_cue_undo(before_map, after_map, "Edit Selected Cues")
            if field in (None, "duration_ms") and parsed_dur is not None:
                self._syncing_basics = True
                self.b_dur.setText(format_mm_ss_ms(parsed_dur))
                self._syncing_basics = False
            self._schedule_preflight()
            if not keep_focus:
                self.cue_table.setFocus(Qt.OtherFocusReason)
            return

        new_num = self.b_number.text().strip()
        if new_num and self.engine.show.is_number_taken(new_num, exclude_id=cue.id):
            self.statusBar().showMessage(f"Cue number '{new_num}' is already in use.", 4000)
            self._syncing_basics = True
            self.b_number.setText(cue.number)
            self._syncing_basics = False
            return
        new_name = self.b_name.text().strip()
        if not new_name:
            if not keep_focus:
                QMessageBox.warning(self, "Invalid Name", "Cue name cannot be blank.")
            self._syncing_basics = True
            self.b_name.setText(cue.name)
            self._syncing_basics = False
            return
        if self.engine.show.is_name_taken(new_name, exclude_id=cue.id):
            if not keep_focus:
                QMessageBox.warning(self, "Duplicate Cue Name", f"Another cue is already named '{new_name}'.")
            self._syncing_basics = True
            self.b_name.setText(cue.name)
            self._syncing_basics = False
            return
        old_num = cue.number
        cue.armed = self.b_armed.isChecked()
        cue.number = new_num
        if new_num != old_num:
            if hasattr(self, "cards_inspector"):
                self.cards_inspector.refresh_cards()
            self._schedule_preflight()
        cue.name = new_name
        cue.notes = self.b_notes.text().strip()
        cue.pre_wait_ms = self.b_pre_wait.value()
        parsed_dur = self._parse_mm_ss_ms(self.b_dur.text())
        if parsed_dur is not None:
            cue.duration_ms = parsed_dur
        self._syncing_basics = True
        self.b_dur.setText(format_mm_ss_ms(cue.duration_ms))
        self._syncing_basics = False
        cue.post_wait_ms = self.b_post_wait.value()
        cue.follow_mode = self.b_follow.currentText()
        raw_hk = self.b_hotkey.text().strip()
        if raw_hk:
            if not self._is_valid_hotkey(raw_hk):
                self._syncing_basics = True
                self.b_hotkey.setText(cue.hotkey or "")
                self._syncing_basics = False
                msg = f"Invalid hotkey '{raw_hk}'. Use a single key or combination (e.g. 9, F1, Ctrl+1)."
                self.statusBar().showMessage(msg, 4500)
                QMessageBox.warning(self, "Invalid Hotkey", msg)
                raw_hk = cue.hotkey or ""
            else:
                conflict = self._check_reserved_hotkey(raw_hk)
                if conflict is not None:
                    self._syncing_basics = True
                    self.b_hotkey.setText(cue.hotkey or "")
                    self._syncing_basics = False
                    msg = f"Hotkey '{raw_hk}' is reserved by QCue ({conflict}). Choose a different key."
                    self.statusBar().showMessage(msg, 4500)
                    QMessageBox.warning(self, "Reserved Hotkey", msg)
                    raw_hk = cue.hotkey or ""
        cue.hotkey = raw_hk or None
        if cue.hotkey and cue.armed:
            self.engine.load_cue(cue.id)
        cue.osc_trigger = self.b_osc.text().strip() or None
        prev_target = cue.target_cue_id
        cue.target_cue_id = self.b_target.currentData()
        cue.skip_if_disarmed = self.b_skip.isChecked()
        if isinstance(cue, FadeCue):
            cue.fade_duration_ms = cue.duration_ms
            cue.stop_target_when_done = self.b_stop_target_btn.isChecked()
            if cue.target_cue_id != prev_target:
                self._bind_fade_cue_targets(cue, switch_tab=True)
        self.cue_model.refresh_cue(cue.id)
        self._commit_cue_inspector_undo(cue, "Edit Basics")
        if not keep_focus:
            self.cue_table.setFocus(Qt.OtherFocusReason)

    _RESERVED_HOTKEYS: dict[str, str] = {
        "esc": "Stop / Blackout",
        "escape": "Stop / Blackout",
        "space": "GO",
        " ": "GO",
        "l": "Load selected cue",
        "s": "Stop selected cue",
        "p": "Pause / Resume selected cue",
        "v": "Preview selected cue",
        "c": "Cycle Follow Mode",
        "g": "Jump to cue",
        "del": "Delete selected cue",
        "delete": "Delete selected cue",
        "backspace": "Delete selected cue",
        "f11": "Toggle Stage Output",
        "`": "Cancel Stop fade",
        "ctrl+l": "Toggle Show Lock",
        "ctrl+s": "Save show",
        "meta+s": "Save show",
        "ctrl+z": "Undo",
        "ctrl+y": "Redo",
        "ctrl+g": "Group selected cues",
        "ctrl+c": "Copy selected cues",
        "ctrl+v": "Paste cues",
        "ctrl+f": "Jump to cue",
        "ctrl+b": "Toggle Blackout",
        "ctrl+o": "Toggle Stage Output",
        "alt+up": "Move cue up",
        "alt+down": "Move cue down",
    }

    _VALID_MODIFIERS = frozenset({"ctrl", "cmd", "command", "meta", "alt", "opt", "option", "shift"})
    _VALID_SPECIAL_KEYS = frozenset({
        "space", "enter", "return", "tab", "esc", "escape",
        "up", "down", "left", "right", "home", "end",
        "pageup", "pgup", "pagedown", "pgdown", "insert", "ins",
        "delete", "del", "backspace",
        *(f"f{i}" for i in range(1, 25)),
    })

    @classmethod
    def _is_valid_hotkey(cls, hotkey: str) -> bool:
        """Allow only a single key or modifier+single-key combination."""
        raw = hotkey.strip().lower()
        if not raw:
            return True
        if raw == "+":
            return True
        parts = [p.strip() for p in raw.split("+")]
        if any(not p for p in parts):
            return False
        keys = [p for p in parts if p not in cls._VALID_MODIFIERS]
        if len(keys) != 1:
            return False
        key = keys[0]
        return len(key) == 1 or key in cls._VALID_SPECIAL_KEYS

    @classmethod
    def _check_reserved_hotkey(cls, hotkey: str) -> str | None:
        """Return the conflicting app action name if hotkey is reserved, else None."""
        norm = hotkey.strip().lower().replace(" ", "")
        norm = norm.replace("cmd+", "meta+").replace("command+", "meta+")
        if norm in cls._RESERVED_HOTKEYS:
            return cls._RESERVED_HOTKEYS[norm]
        return cls._RESERVED_HOTKEYS.get(hotkey.strip().lower())

    def _on_cue_field_edited(self, cue_id: str, field: str, old_val: Any, new_val: Any) -> None:
        if field == "hotkey" and new_val:
            if not self._is_valid_hotkey(str(new_val)):
                msg = f"Invalid hotkey '{new_val}'. Use a single key or combination (e.g. 9, F1, Ctrl+1)."
                self.statusBar().showMessage(msg, 4500)
                QMessageBox.warning(self, "Invalid Hotkey", msg)
                self.cue_model.refresh_cue(cue_id)
                return
            conflict = self._check_reserved_hotkey(str(new_val))
            if conflict is not None:
                msg = f"Hotkey '{new_val}' is reserved by QCue ({conflict}). Choose a different key."
                self.statusBar().showMessage(msg, 4500)
                QMessageBox.warning(self, "Reserved Hotkey", msg)
                self.cue_model.refresh_cue(cue_id)
                return
        if field == "number" and self.engine.show.is_number_taken(str(new_val), exclude_id=cue_id):
            self.statusBar().showMessage(f"Cue number '{new_val}' is already in use.", 4000)
            self.cue_model.refresh_cue(cue_id)
            return
        if field == "name":
            cleaned = str(new_val).strip()
            if not cleaned or self.engine.show.is_name_taken(cleaned, exclude_id=cue_id):
                self.statusBar().showMessage(f"Cue name '{cleaned}' must be unique and non-empty.", 4000)
                self.cue_model.refresh_cue(cue_id)
                return
            new_val = cleaned
        cmd = EditCueFieldCommand(self.cue_model, self.engine.show, cue_id, field, old_val, new_val)
        self.undo_stack.push(cmd)
        if field == "hotkey" and new_val:
            c = self.engine.show.get_cue(cue_id)
            if c is not None and c.armed:
                self.engine.load_cue(cue_id)
        if field == "duration_ms":
            c = self.engine.show.get_cue(cue_id)
            if isinstance(c, (AudioCue, VideoCue)) and int(getattr(c, "end_time_ms", 0)) > 0:
                rate = max(0.1, float(getattr(c, "playback_rate", 1.0) or 1.0))
                c.end_time_ms = int(c.start_time_ms) + int(round(int(new_val) * rate))
                self.cue_model.refresh_cue(cue_id)
        sel = self._selected_cue()
        if sel is not None and sel.id == cue_id:
            self._sync_inspector_to_cue(sel)

    def _on_editor_active_changed(self, active: bool) -> None:
        self._editor_active = active
        self._update_spacebar_indicator()

    def _on_focus_changed(self, _old, new) -> None:
        self._update_spacebar_indicator(new)

    def _is_spacebar_armed(self) -> bool:
        focus_widget = QApplication.focusWidget()
        in_text = isinstance(
            focus_widget, (QLineEdit, QTextEdit, QPlainTextEdit, QSpinBox, QDoubleSpinBox, QComboBox)
        )
        return (not self._editor_active) and (not in_text)

    def _run_if_armed(self, fn) -> None:
        if self._is_spacebar_armed():
            fn()

    def show_lock_toast(self) -> None:
        """Display an unintrusive floating toast when user attempts an edit while Show Lock is active."""
        self._lock_toast.adjustSize()
        x = max(12, self.width() - self._lock_toast.width() - 18)
        y = max(12, self.height() - self._lock_toast.height() - 36)
        self._lock_toast.move(x, y)
        self._lock_toast.raise_()
        self._lock_toast.show()
        self._lock_toast_timer.start(1800)

    def eventFilter(self, obj, event) -> bool:
        if self.engine.show.settings.show_locked and isinstance(obj, QWidget):
            # Allow tab switching on inspector_tabs.tabBar(), row selection in cue_table, and transport hotkeys
            if (
                self.inspector_tabs.isAncestorOf(obj)
                and obj is not self.inspector_tabs.tabBar()
                and not self.inspector_tabs.tabBar().isAncestorOf(obj)
            ):
                if event.type() in (QEvent.MouseButtonPress, QEvent.MouseButtonDblClick, QEvent.Wheel):
                    self.show_lock_toast()
                    return True
                if event.type() == QEvent.KeyPress and event.key() not in (
                    Qt.Key_Space,
                    Qt.Key_Escape,
                    Qt.Key_P,
                    Qt.Key_Tab,
                    Qt.Key_Backtab,
                ):
                    self.show_lock_toast()
                    return True
            if (obj is self.cue_table or self.cue_table.isAncestorOf(obj)) and event.type() == QEvent.MouseButtonDblClick:
                self.show_lock_toast()
                return True
        port_spin = getattr(self, "osc_p_port", None)
        osc_patch_fields = (
            getattr(self, "osc_p_name", None),
            getattr(self, "osc_p_host", None),
            port_spin,
            port_spin.lineEdit() if port_spin is not None else None,
        )
        osc_cue_fields = (
            getattr(self, "o_addr_edit", None),
            getattr(self, "o_args_edit", None),
        )
        if event.type() == QEvent.ShortcutOverride and event.key() == Qt.Key_Escape:
            if obj in osc_patch_fields or obj in osc_cue_fields:
                event.accept()
                return True
        if event.type() == QEvent.KeyPress and event.key() == Qt.Key_Escape:
            if obj in osc_patch_fields:
                item = self.osc_patch_list.currentItem()
                if item is not None:
                    self._on_osc_patch_selected(item)
                else:
                    self.osc_p_name.clear()
                    self.osc_p_host.setText("127.0.0.1")
                    self.osc_p_port.setValue(53000)
                    self._update_osc_patch_buttons()
                obj.clearFocus()
                self.cue_table.setFocus()
                return True
            if obj in osc_cue_fields:
                cue = self._selected_cue()
                self._syncing_osc = True
                try:
                    if isinstance(cue, OscCue):
                        self.o_addr_edit.setText(cue.osc_address)
                        self.o_args_edit.setText(cue.osc_args)
                    obj.clearFocus()
                    self.cue_table.setFocus()
                finally:
                    self._syncing_osc = False
                return True
        if event.type() == QEvent.KeyPress and event.key() in (Qt.Key_Return, Qt.Key_Enter):
            fw = QApplication.focusWidget()
            if fw is not None and fw.window() is self and self.isAncestorOf(fw):
                spin = fw.parent() if isinstance(fw.parent(), (QSpinBox, QDoubleSpinBox)) else (
                    fw if isinstance(fw, (QSpinBox, QDoubleSpinBox)) else None
                )
                if spin is not None:
                    spin.interpretText()
                    spin.clearFocus()
                    self.cue_table.setFocus(Qt.OtherFocusReason)
                    return True
                if isinstance(fw, QLineEdit):
                    fw.returnPressed.emit()
                    fw.clearFocus()
                    self.cue_table.setFocus(Qt.OtherFocusReason)
                    return True
        if event.type() == QEvent.KeyPress and self._is_spacebar_armed():
            if event.key() not in (Qt.Key_Control, Qt.Key_Shift, Qt.Key_Alt, Qt.Key_Meta, Qt.Key_unknown):
                mods = event.modifiers()
                combo_parts: list[str] = []
                if mods & Qt.ControlModifier:
                    combo_parts.append("ctrl")
                if mods & Qt.AltModifier:
                    combo_parts.append("alt")
                if mods & Qt.MetaModifier:
                    combo_parts.append("meta")
                if mods & Qt.ShiftModifier:
                    combo_parts.append("shift")
                base_key = QKeySequence(event.key()).toString().strip().lower()
                if base_key:
                    combo_parts.append(base_key)
                    pressed_norm = "+".join(combo_parts)
                    def _norm_hk(raw: str) -> str:
                        s = raw.strip().lower().replace(" ", "")
                        s = s.replace("cmd+", "meta+").replace("command+", "meta+").replace("opt+", "alt+").replace("option+", "alt+")
                        parts = [p for p in s.split("+") if p]
                        mod_order = {"ctrl": 0, "alt": 1, "meta": 2, "shift": 3}
                        m = sorted((p for p in parts if p in mod_order), key=lambda p: mod_order[p])
                        k = [p for p in parts if p not in mod_order]
                        return "+".join(m + k)
                    go_hk = str(getattr(self.engine.show.settings, "go_hotkey", "") or "").strip()
                    stop_hk = str(getattr(self.engine.show.settings, "stop_hotkey", "") or "").strip()
                    prev_hk = str(getattr(self.engine.show.settings, "prev_cue_hotkey", "") or "").strip()
                    next_hk = str(getattr(self.engine.show.settings, "next_cue_hotkey", "") or "").strip()
                    if go_hk and _norm_hk(go_hk) == pressed_norm:
                        self._trigger_go()
                        return True
                    if stop_hk and _norm_hk(stop_hk) == pressed_norm:
                        self._on_escape_pressed()
                        return True
                    if prev_hk and _norm_hk(prev_hk) == pressed_norm:
                        self._move_cue_selection(-1)
                        return True
                    if next_hk and _norm_hk(next_hk) == pressed_norm:
                        self._move_cue_selection(1)
                        return True
                    matched = [
                        cue
                        for cue in self.engine.show.cues
                        if cue.hotkey and _norm_hk(cue.hotkey) == pressed_norm
                    ]
                    matched_specials = [
                        sp
                        for sp in getattr(self.engine.show, "special_lx_cues", [])
                        if sp.hotkey and _norm_hk(sp.hotkey) == pressed_norm
                    ]
                    if matched or matched_specials:
                        for cue in matched:
                            self.engine.trigger_out_of_band(cue.id, source="hotkey")
                        for sp in matched_specials:
                            self.engine.toggle_special_lx(sp.id, source="hotkey")
                        names = ", ".join([c.name for c in matched] + [s.name for s in matched_specials])
                        hk_disp = matched[0].hotkey if matched else matched_specials[0].hotkey
                        self.statusBar().showMessage(f"Hotkey [{hk_disp}] -> {names}", 2500)
                        return True
        return super().eventFilter(obj, event)

    def _on_combo_activated(self, combo: QComboBox) -> None:
        combo.clearFocus()
        self.cue_table.setFocus(Qt.OtherFocusReason)
        self._update_spacebar_indicator(self.cue_table)

    def _update_spacebar_indicator(self, focus_widget=None) -> None:
        if focus_widget is None:
            focus_widget = QApplication.focusWidget()
        in_text = isinstance(
            focus_widget, (QLineEdit, QTextEdit, QPlainTextEdit, QSpinBox, QDoubleSpinBox)
        ) or (isinstance(focus_widget, QComboBox) and focus_widget.isEditable())
        armed = (not self._editor_active) and (not in_text)
        if armed:
            self.spacebar_led.setText("SPACEBAR ARMED")
            self.spacebar_led.setStyleSheet(
                "background-color: #1E5631; color: #E6ECE8; padding: 3px 8px; border-radius: 3px; font-weight: 700;"
            )
        else:
            self.spacebar_led.setText("TEXT INPUT")
            self.spacebar_led.setStyleSheet(
                "background-color: #6B4C11; color: #E6ECE8; padding: 3px 8px; border-radius: 3px; font-weight: 700;"
            )

    def _move_cue_selection(self, delta: int) -> None:
        total = self.cue_model.rowCount()
        if total <= 0:
            return
        cur_row = -1
        sel_model = self.cue_table.selectionModel()
        sel_rows = sel_model.selectedRows() if sel_model is not None else []
        if sel_rows:
            cur_row = sel_rows[0].row()
        elif self.engine.standby_cue_id:
            cur_row = self.cue_model.row_for_cue(self.engine.standby_cue_id)
        if cur_row < 0:
            target = 0 if delta >= 0 else total - 1
        else:
            target = max(0, min(total - 1, cur_row + delta))
        self.cue_table.selectRow(target)
        cue = self.cue_model.cue_at(target)
        if cue is not None:
            self.engine.set_standby(cue.id)
            self._sync_inspector_to_cue(cue)
        self.cue_table.scrollTo(self.cue_model.index(target, 0))

    def _trigger_go(self) -> None:
        if self._editor_active:
            return
        fired_id = self.engine.go()
        if fired_id and not self.engine.audition_mode:
            self._ensure_stage_window_for_cue_id(fired_id)
        if self.engine.standby_cue_id:
            row = self.cue_model.row_for_cue(self.engine.standby_cue_id)
            if row >= 0:
                self.cue_table.selectRow(row)
        else:
            self.cue_table.clearSelection()
            self.cue_table.selectionModel().clearCurrentIndex()

    def _on_escape_pressed(self) -> None:
        if self._editor_active:
            self.cue_table.setFocus(Qt.OtherFocusReason)
        self.engine.panic()

    def _cancel_panic(self) -> None:
        if self.engine.cancel_panic():
            self.cue_model.refresh_all()
            self.statusBar().showMessage("STOP cancelled — restored previous playback & levels", 3000)

    def _load_selected(self) -> None:
        cue = self._selected_cue()
        if cue:
            self.engine.load_cue(cue.id)

    def _stop_selected(self) -> None:
        cue = self._selected_cue()
        active_states = (CueState.PRE_WAIT, CueState.RUNNING, CueState.PAUSED, CueState.POST_WAIT)
        if cue and self.engine.get_state(cue.id) in active_states:
            self.engine.stop_cue(cue.id)
            return
        stopped_any = False
        for cid in list(self.engine.active_cue_ids()):
            if self.engine.get_state(cid) in active_states:
                self.engine.stop_cue(cid)
                stopped_any = True
        if not stopped_any and cue:
            self.engine.stop_cue(cue.id)

    def _pause_selected(self) -> None:
        cue = self._selected_cue()
        if cue and self.engine.get_state(cue.id) in (CueState.RUNNING, CueState.PAUSED):
            self.engine.pause_resume_cue(cue.id)
            return
        for cid in self.engine.active_cue_ids():
            if self.engine.get_state(cid) in (CueState.RUNNING, CueState.PAUSED):
                self.engine.pause_resume_cue(cid)
                return
        if cue:
            self.engine.pause_resume_cue(cue.id)

    def _cycle_follow_selected(self) -> None:
        if self.engine.show.settings.show_locked:
            return
        cue = self._selected_cue()
        if cue is None:
            return
        order = ["none", "auto_continue", "auto_follow"]
        cur = cue.follow_mode if cue.follow_mode in order else "none"
        nxt = order[(order.index(cur) + 1) % len(order)]
        self.undo_stack.push(EditCueFieldCommand(self.cue_model, self.engine.show, cue.id, "follow_mode", cur, nxt))
        self._cue_snapshots[cue.id] = copy.deepcopy(cue)
        self._syncing_basics = True
        try:
            self.b_follow.setCurrentText(nxt)
        finally:
            self._syncing_basics = False
        self.statusBar().showMessage(f"Follow Mode -> {nxt}", 2500)

    def _on_engine_state_change(self, cue_id: str) -> None:
        if self.engine.show.get_special_lx(cue_id) is not None:
            if hasattr(self, "specials_inspector"):
                self.specials_inspector.refresh_states()
            if hasattr(self, "cards_inspector"):
                self.cards_inspector.refresh_cards()
            return
        self.cue_model.refresh_cue(cue_id)
        cue = self.engine.show.get_cue(cue_id)
        if isinstance(cue, (VideoCue, ImageCue, TextCue)):
            st = self.engine.get_state(cue_id)
            if st == CueState.RUNNING:
                if not self.engine.audition_mode:
                    self._visual_cue_triggered.emit(cue_id)
                self._sync_audition_stage_window()
            elif st in (CueState.COMPLETED, CueState.LOADED, CueState.STOPPED):
                self._on_visual_layers_idle()
                self._sync_audition_stage_window()

    def _sync_audition_stage_window(self) -> None:
        disp = int(getattr(self.engine.show.settings, "audition_video_display", -1))
        has_aud = any(l.audition for l in self.video.snapshot_layers(include_audition=True))
        if disp >= 0 and has_aud:
            if self.audition_stage_window is None:
                self.audition_stage_window = StageOutputWindow(
                    self.engine.show, self.video, display_index=disp, fullscreen=False, include_audition=True
                )
            else:
                self.audition_stage_window.position_on_display(disp, fullscreen=False)
            self.audition_stage_window.show()
            self.audition_stage_window.raise_()
        elif self.audition_stage_window is not None:
            self.audition_stage_window.hide()

    def _on_test_pattern_toggled(self, enabled: bool) -> None:
        if enabled:
            self._toggle_stage_output(True)
        elif not self._display_blackout_active and not self.video.snapshot_layers(include_audition=True):
            self._toggle_stage_output(False)

    def _on_web_mapping_changed(self, reason: str) -> None:
        if reason == "test_pattern":
            enabled = bool(self.video.test_pattern)
            if self.surface_editor.test_grid_chk.isChecked() != enabled:
                self.surface_editor.test_grid_chk.setChecked(enabled)
            elif enabled:
                self._toggle_stage_output(True)
        if hasattr(self, "_mark_dirty"):
            self._mark_dirty()
        if hasattr(self.surface_editor, "mesh_canvas"):
            self.surface_editor.mesh_canvas.update()
        else:
            self.surface_editor.update()
        if self.stage_window is not None:
            self.stage_window.update()

    def _on_visual_layers_idle(self) -> None:
        if self._display_blackout_active or self.video.test_pattern:
            return
        if not self.video.snapshot_layers(include_audition=True):
            if self.stage_window is not None and self.stage_window.isVisible():
                self._toggle_stage_output(False)

    def _toggle_display_blackout(self, enabled: bool) -> None:
        self._display_blackout_active = bool(enabled)
        if enabled:
            self.stage_mode_combo.setCurrentText("Fullscreen")
            if self.stage_window is None or not self.stage_window.isVisible():
                self._toggle_stage_output(True)
            else:
                self.stage_window.showFullScreen()
                self.stage_window.raise_()
        else:
            if not self.video.snapshot_layers(include_audition=True) and not self.video.test_pattern:
                if self.stage_window is not None and self.stage_window.isVisible():
                    self._toggle_stage_output(False)

    def _preview_selected(self) -> None:
        cue = self._selected_cue()
        if cue:
            self.engine.preview_cue(cue.id)

    def _toggle_blackout(self) -> None:
        active = self.engine.toggle_blackout()
        self.blackout_btn.setChecked(active)

    def _populate_toolbar_displays(self, set_default_mode: bool = False) -> None:
        prev_disp = self.stage_display_combo.currentData()
        self.stage_display_combo.blockSignals(True)
        self.stage_display_combo.clear()
        screens = QGuiApplication.screens()
        if not screens:
            self.stage_display_combo.addItem("Out: Disp 0", 0)
        else:
            for idx, scr in enumerate(screens):
                g = scr.geometry()
                self.stage_display_combo.addItem(f"Out {idx}: {scr.name()} ({g.width()}x{g.height()})", idx)
        if prev_disp is not None and self.stage_display_combo.findData(prev_disp) >= 0:
            self.stage_display_combo.setCurrentIndex(self.stage_display_combo.findData(prev_disp))
        elif len(screens) > 1:
            self.stage_display_combo.setCurrentIndex(1)
        else:
            self.stage_display_combo.setCurrentIndex(0)

        if set_default_mode:
            self.stage_mode_combo.blockSignals(True)
            self.stage_mode_combo.setCurrentText("Fullscreen" if len(screens) > 1 else "Windowed")
            self.stage_mode_combo.blockSignals(False)
        self.stage_display_combo.blockSignals(False)

    def _is_stage_fullscreen(self) -> bool:
        return self.stage_mode_combo.currentText() == "Fullscreen"

    def _on_toolbar_display_changed(self) -> None:
        idx = int(self.stage_display_combo.currentData() or 0)
        fs = self._is_stage_fullscreen()
        if self.engine.show.surfaces:
            self.engine.show.surfaces[0].display_index = idx
        if self.stage_window is not None:
            self.stage_window.position_on_display(idx, fullscreen=fs)
            if self.stage_window.isVisible():
                if fs:
                    self.stage_window.showFullScreen()
                else:
                    self.stage_window.showNormal()
                    self.stage_window.position_on_display(idx, fullscreen=False)

    def _on_surface_display_changed(self, idx: int) -> None:
        c_idx = self.stage_display_combo.findData(idx)
        if c_idx >= 0:
            self.stage_display_combo.blockSignals(True)
            self.stage_display_combo.setCurrentIndex(c_idx)
            self.stage_display_combo.blockSignals(False)
        if self.stage_window is not None:
            self.stage_window.position_on_display(idx, fullscreen=self._is_stage_fullscreen())

    def _toggle_stage_output(self, enabled: bool) -> None:
        if enabled:
            self._populate_toolbar_displays()
            disp = int(self.stage_display_combo.currentData() or 0)
            fs = self._is_stage_fullscreen()
            if self.stage_window is None:
                self.stage_window = StageOutputWindow(
                    self.engine.show, self.video, display_index=disp, fullscreen=fs
                )
            else:
                self.stage_window.position_on_display(disp, fullscreen=fs)
            if fs:
                self.stage_window.showFullScreen()
            else:
                self.stage_window.show()
            self.stage_window.raise_()
        elif self.stage_window is not None:
            self.stage_window.hide()

    def _set_auto_number(self, enabled: bool) -> None:
        self.engine.show.settings.auto_number_cues = bool(enabled)

    def _set_show_locked(self, locked: bool) -> None:
        self.engine.show.settings.show_locked = bool(locked)
        self.cue_model.set_locked(locked)
        self.cue_table.set_locked(locked)
        self.light_inspector.set_locked(locked)
        if hasattr(self, "specials_inspector"):
            self.specials_inspector.set_locked(locked)
        if hasattr(self, "cards_inspector"):
            self.cards_inspector.set_locked(locked)
        if hasattr(self, "remote_access_inspector"):
            self.remote_access_inspector.set_locked(locked)
        self.add_cue_btn.setEnabled(not locked)
        self.group_sel_btn.setEnabled(not locked)

    def _validate_special_hotkey(self, raw_hk: str) -> str | None:
        if not self._is_valid_hotkey(raw_hk):
            return f"Invalid hotkey '{raw_hk}'. Use a single key or combination (e.g. 9, F1, Ctrl+1)."
        conflict = self._check_reserved_hotkey(raw_hk)
        if conflict:
            return f"Hotkey '{raw_hk}' is reserved by QCue ({conflict}). Choose a different key."
        return None

    def _on_specials_modified(self) -> None:
        if hasattr(self, "cards_inspector"):
            self.cards_inspector.refresh_cards()

    def _on_create_special_lx(
        self, fixture_states: dict, suggested_name: str, row_color: object
    ) -> None:
        if self.engine.show.settings.show_locked or not fixture_states:
            return
        default_name = self.engine.show.unique_special_name(suggested_name or "Special LX")
        name, ok = QInputDialog.getText(
            self, "Create Special LX", "Special LX name:", text=default_name
        )
        if not ok or not name.strip():
            return
        dur = max(0, int(getattr(self.engine.show.settings, "default_light_fade_ms", 1000) or 0))
        sp = SpecialLXCue(
            name=name.strip(),
            duration_ms=dur,
            fixture_states=fixture_states,
            row_color=str(row_color) if row_color else None,
        )
        self.engine.show.special_lx_cues.append(sp)
        self.specials_inspector.refresh()
        self.cards_inspector.refresh_cards()
        self.statusBar().showMessage(
            f"Created Special LX '{sp.name}' ({len(sp.fixture_states)} fixture(s))", 3000
        )

    def _on_add_to_special_lx(self, special_id: str, fixture_states: dict) -> None:
        if self.engine.show.settings.show_locked or not fixture_states:
            return
        sp = self.engine.show.get_special_lx(special_id)
        if sp is None:
            return
        for ch_key, st in fixture_states.items():
            sp.fixture_states[str(ch_key)] = dict(st)
        self.artnet.update_special_lx_states(sp.id, sp.fixture_states)
        self.specials_inspector.refresh_states()
        self.statusBar().showMessage(
            f"Updated Special LX '{sp.name}' ({len(sp.fixture_states)} fixture(s))", 3000
        )

    def _on_remove_special_lx(self, special_id: str) -> None:
        if self.engine.show.settings.show_locked:
            return
        self.engine.deactivate_special_lx(special_id, source="remove")
        self.artnet.remove_special_lx(special_id)
        self.engine.show.special_lx_cues = [
            sp for sp in self.engine.show.special_lx_cues if sp.id != special_id
        ]
        self.specials_inspector.refresh()
        self.cards_inspector.refresh_cards()

    def _on_add_specials_to_cards(self, specials: list) -> None:
        if not specials:
            return
        added, notes = self.cards_inspector.add_specials_to_cards(specials)
        if added > 0:
            msg = f"Added {added} Special LX cue(s) to Cards."
            if notes:
                msg += f" ({', '.join(notes)})"
            self.statusBar().showMessage(msg, 3500)
        elif notes:
            self.statusBar().showMessage(f"Could not add to Cards ({', '.join(notes)}).", 3500)

    def _nudge_selected_row(self, delta: int) -> None:
        if self.engine.show.settings.show_locked:
            return
        idx = self.cue_table.currentIndex()
        if not idx.isValid():
            return
        from_row = idx.row()
        to_row = max(0, min(self.cue_model.rowCount() - 1, from_row + delta))
        if from_row != to_row:
            self._on_move_cue_requested(from_row, to_row)

    def _on_move_cue_requested(self, from_row: int, to_row: int) -> None:
        if self.engine.show.settings.show_locked:
            return
        src_cue = self.cue_model.cue_at(from_row)
        if src_cue is None:
            return
        show = self.engine.show
        dst_cue = self.cue_model.cue_at(to_row)
        prev_cue = self.cue_model.cue_at(to_row - 1) if to_row > 0 else None

        target_gid: str | None = None
        target_gpos = 0
        target_show_idx = show.cue_index(dst_cue.id) if dst_cue is not None else len(show.cues)

        # Only non-group cues can be dragged into a group
        if not isinstance(src_cue, GroupCue):
            dst_parent = show.parent_group_of(dst_cue.id) if dst_cue is not None else None
            if dst_parent is not None:
                # Dropping directly before a child of dst_parent -> insert right before that child
                target_gid = dst_parent.id
                target_gpos = dst_parent.children.index(dst_cue.id)
            elif prev_cue is not None:
                prev_parent = show.parent_group_of(prev_cue.id)
                if isinstance(prev_cue, GroupCue) and prev_cue.expanded and prev_cue.children:
                    # Dropping right beneath an expanded group header -> insert at top of group
                    target_gid = prev_cue.id
                    target_gpos = 0
                elif prev_parent is not None and dst_cue is None:
                    # Dropping at the very bottom right after a group's last child -> keep outside
                    target_gid = None
                elif prev_parent is not None and dst_cue is not None and show.parent_group_of(dst_cue.id) is prev_parent:
                    target_gid = prev_parent.id
                    target_gpos = prev_parent.children.index(dst_cue.id)

        self.undo_stack.push(
            ReorderCueCommand(
                self.cue_model,
                self.engine,
                src_cue.id,
                target_gid,
                target_gpos,
                target_show_idx,
                self.cue_table,
            )
        )

    def _on_drop_into_group(self, from_row: int, group_id: str) -> None:
        if self.engine.show.settings.show_locked:
            return
        src_cue = self.cue_model.cue_at(from_row)
        if src_cue is None or src_cue.id == group_id:
            return
        self.undo_stack.push(MoveIntoGroupCommand(self.cue_model, self.engine, src_cue.id, group_id))
        row = self.cue_model.row_for_cue(src_cue.id)
        if row >= 0:
            self.cue_table.selectRow(row)

    def _copy_web_remote_url(self, url: str) -> None:
        if not url:
            return
        QApplication.clipboard().setText(url)
        self.statusBar().showMessage(f"Copied {url} to clipboard", 2500)

    def _restart_web_remote(self, port: int) -> None:
        self.web_remote.stop()
        self.web_remote.port = int(port)
        try:
            url = self.web_remote.start()
            self.web_remote_url_label.setText(
                f'Web Remote: <a href="{url}" style="color: #8ab4f8; text-decoration: none;">{url}</a>  Port:'
            )
            self.web_remote_url_label.setCursor(Qt.PointingHandCursor)
        except OSError:
            self.web_remote_url_label.setText(f"Web Remote: port {port} unavailable  Port:")
            self.web_remote_url_label.setCursor(Qt.ArrowCursor)

    def _on_web_remote_port_changed(self, port: int) -> None:
        self.engine.show.settings.web_remote_port = int(port)
        self._restart_web_remote(int(port))

    def _on_web_layout_changed(self, layout: object) -> None:
        if isinstance(layout, dict):
            QSettings("QCue", "ShowCue").setValue("web_remote_panel_layout", json.dumps(layout))

    def _add_selected_cues_to_cards(self) -> None:
        cues = self._selected_cues()
        if not cues:
            return
        added, notes = self.cards_inspector.add_cues_to_cards(cues)
        if added > 0:
            for c in cues:
                self.cue_model.refresh_cue(c.id)
            msg = f"Added {added} cue(s) to Cards."
            if notes:
                msg += f" ({', '.join(notes)})"
            self.statusBar().showMessage(msg, 4000)
        elif notes:
            self.statusBar().showMessage(f"Could not add to Cards: {', '.join(notes)}.", 5000)

    def _on_cards_modified(self) -> None:
        if self._restoring_undo:
            return
        after = copy.deepcopy(self.engine.show.cards_grid)
        before = getattr(self, "_cards_snapshot", after)
        if before == after:
            return
        win = self

        class _CardsGridCommand(QUndoCommand):
            def __init__(self) -> None:
                super().__init__("Edit Cards")

            def _apply(self, state: dict[str, Any]) -> None:
                win._restoring_undo = True
                try:
                    win.engine.show.cards_grid = copy.deepcopy(state)
                    win._cards_snapshot = copy.deepcopy(state)
                    win.cards_inspector.bind_show(win.engine.show)
                finally:
                    win._restoring_undo = False

            def undo(self) -> None:
                self._apply(before)

            def redo(self) -> None:
                self._apply(after)

        self._cards_snapshot = copy.deepcopy(after)
        self._schedule_preflight()
        self.undo_stack.push(_CardsGridCommand())

    def _ensure_stage_window_for_cue_id(self, cue_id: str) -> None:
        if self.engine.audition_mode:
            return
        cue = self.engine.show.get_cue(cue_id)
        if not isinstance(cue, (VideoCue, ImageCue, TextCue)):
            return
        dm = getattr(cue, "display_mode", "auto")
        if dm == "windowed":
            self.stage_mode_combo.setCurrentText("Windowed")
        elif dm == "fullscreen":
            self.stage_mode_combo.setCurrentText("Fullscreen")
        if self.stage_window is None or not self.stage_window.isVisible():
            self._toggle_stage_output(True)

    def _trigger_card_cue(self, cue_id: str) -> None:
        fired_id = self.engine.trigger_out_of_band(cue_id, source="card")
        if fired_id and not self.engine.audition_mode:
            self._ensure_stage_window_for_cue_id(fired_id)

    def _on_group_modified(self) -> None:
        self.cue_model.refresh_all()
        c = self._selected_cue()
        if isinstance(c, GroupCue):
            self._commit_cue_inspector_undo(c, "Edit Group Cue")

    def _toggle_group_expanded(self, group_id: str) -> None:
        grp = self.engine.show.get_cue(group_id)
        if isinstance(grp, GroupCue):
            grp.expanded = not grp.expanded
            self.cue_model.refresh_all()
            row = self.cue_model.row_for_cue(grp.id)
            if row >= 0:
                self.cue_table.selectRow(row)
            self.group_inspector.bind_cue(grp)

    def _group_selected_cues(self, mode: str = GroupMode.TIMELINE.value) -> None:
        if self.engine.show.settings.show_locked:
            return
        sel = self.cue_table.selectionModel()
        rows = sorted({idx.row() for idx in sel.selectedRows()}) if sel else []
        chosen: list[BaseCue] = []
        for r in rows:
            c = self.cue_model.cue_at(r)
            if c is not None and not isinstance(c, GroupCue):
                chosen.append(c)
        if not chosen:
            cur = self._selected_cue()
            if cur is not None and not isinstance(cur, GroupCue):
                chosen = [cur]

        num = self.engine.show.next_cue_number()
        u = self.engine.show.unique_cue_name
        mode_tag = "Playlist" if mode == GroupMode.PLAYLIST.value else "Timeline"
        grp = GroupCue(
            number=num,
            name=u(f"{mode_tag} Group {num or 'New'}"),
            mode=mode,
            children=[c.id for c in chosen],
            expanded=True,
        )
        self.undo_stack.push(GroupCuesCommand(self.cue_model, self.engine, grp, [c.id for c in chosen]))

        g_row = self.cue_model.row_for_cue(grp.id)
        if g_row >= 0:
            self.cue_table.selectRow(g_row)
        self.engine.set_standby(grp.id)
        self.group_inspector.bind_cue(grp)
        self.inspector_tabs.setCurrentWidget(self.group_inspector)

    def _ungroup_selected(self) -> None:
        if self.engine.show.settings.show_locked:
            return
        cue = self._selected_cue()
        if isinstance(cue, GroupCue):
            self._ungroup_group_id(cue.id)
        elif cue is not None:
            parent = self.engine.show.parent_group_of(cue.id)
            if parent is not None:
                self._ungroup_group_id(parent.id)

    def _ungroup_group_id(self, group_id: str) -> None:
        if self.engine.show.settings.show_locked:
            return
        grp = self.engine.show.get_cue(group_id)
        if isinstance(grp, GroupCue):
            first_child_id = grp.children[0] if grp.children else None
            self.undo_stack.push(UngroupCommand(self.cue_model, self.engine, group_id))
            self.group_inspector.bind_cue(None)
            if first_child_id:
                r = self.cue_model.row_for_cue(first_child_id)
                if r >= 0:
                    self.cue_table.selectRow(r)

    def _remove_selected_from_group(self) -> None:
        if self.engine.show.settings.show_locked:
            return
        cue = self._selected_cue()
        if cue is not None:
            parent = self.engine.show.parent_group_of(cue.id)
            if parent is not None:
                parent.children = [cid for cid in parent.children if cid != cue.id]
                self.cue_model.refresh_all()
                self.group_inspector.bind_cue(parent)

    def _stored_media_path(self, abs_path: str | Path) -> str:
        if self._show_path is not None:
            return make_relative_media_path(abs_path, self._show_path.parent)
        return str(abs_path)

    def import_dropped_files(self, paths: list[str], insert_row: int | None = None) -> int:
        """Create Audio/Video/Image cues from dropped desktop files, prompting to re-encode incompatible video."""
        if self.engine.show.settings.show_locked:
            return 0
        row = len(self.engine.show.cues) if insert_row is None else max(0, min(len(self.engine.show.cues), insert_row))
        added = 0
        project_root = self._show_path.parent if self._show_path else None
        default_surf = self.engine.show.surfaces[0].id if self.engine.show.surfaces else "s-main-scrim"

        for raw_path in paths:
            p = Path(raw_path)
            kind = classify_media_extension(p)
            if kind is None:
                continue
            num = self.engine.show.next_cue_number()
            stem = self.engine.show.unique_cue_name(p.stem)

            if kind == "audio":
                st = self.engine.show.settings
                cue = AudioCue(
                    number=num,
                    name=stem,
                    file_path=self._stored_media_path(p),
                    gain_db=st.default_audio_gain_db,
                    fade_in_ms=st.default_audio_fade_in_ms,
                    fade_out_ms=st.default_audio_fade_out_ms,
                    follow_mode=st.default_follow_by_type.get("audio", st.default_follow_mode),
                )
                extract_peaks_async(p, lambda wf, c=cue: self._on_dropped_audio_peaks(c, wf), project_root=project_root)
            elif kind == "image":
                probe = probe_media(p)
                img_path = p
                if exceeds_1080p(probe.width, probe.height):
                    choice, target_res = self._maybe_offer_resize(p.name, probe.width, probe.height, is_image=True)
                    if choice == "cancel":
                        continue
                    if choice == "resize" and target_res is not None:
                        ok, out_p, msg = resize_image_file(p, project_root=project_root, max_size=target_res)
                        if ok and out_p is not None:
                            img_path = out_p
                        else:
                            QMessageBox.warning(self, "Image Resize Failed", msg)
                st = self.engine.show.settings
                cue = ImageCue(
                    number=num,
                    name=stem,
                    file_path=self._stored_media_path(img_path),
                    surface_id=default_surf,
                    follow_mode=st.default_follow_by_type.get("image", st.default_follow_mode),
                )
            elif kind == "video":
                probe = probe_media(p)
                if not probe.compatible:
                    choice = self._prompt_incompatible_codec(p.name, probe.reason)
                    if choice == "cancel":
                        continue
                    st = self.engine.show.settings
                    cue = VideoCue(
                        number=num,
                        name=stem,
                        file_path=self._stored_media_path(p),
                        duration_ms=probe.duration_ms,
                        end_time_ms=probe.duration_ms,
                        surface_id=default_surf,
                        follow_mode=st.default_follow_by_type.get("video", st.default_follow_mode),
                    )
                    self.undo_stack.push(InsertCueCommand(self.cue_model, self.engine, cue, row))
                    row += 1
                    added += 1
                    if choice == "reencode":
                        self._reencode_video_cue(cue, source_override=p)
                    continue
                resize_res: tuple[int, int] | None = None
                if exceeds_1080p(probe.width, probe.height):
                    choice, target_res = self._maybe_offer_resize(p.name, probe.width, probe.height, is_image=False)
                    if choice == "cancel":
                        continue
                    if choice == "resize":
                        resize_res = target_res
                st = self.engine.show.settings
                cue = VideoCue(
                    number=num,
                    name=stem,
                    file_path=self._stored_media_path(p),
                    duration_ms=probe.duration_ms,
                    end_time_ms=probe.duration_ms,
                    surface_id=default_surf,
                    follow_mode=st.default_follow_by_type.get("video", st.default_follow_mode),
                )
                if resize_res is not None:
                    self.undo_stack.push(InsertCueCommand(self.cue_model, self.engine, cue, row))
                    row += 1
                    added += 1
                    self._start_video_transcode(cue, p, resolution=resize_res)
                    continue
            else:
                continue

            self.undo_stack.push(InsertCueCommand(self.cue_model, self.engine, cue, row))
            row += 1
            added += 1

        if added:
            self.cue_table.selectRow(max(0, row - 1))
            self.statusBar().showMessage(f"Imported {added} cue(s) via drag-and-drop", 4000)
        return added

    def _on_dropped_audio_peaks(self, cue: AudioCue, wf) -> None:
        if cue.duration_ms == 0 and wf.duration_ms > 0:
            cue.duration_ms = wf.duration_ms
            cue.end_time_ms = wf.duration_ms
            self.cue_model.refresh_cue(cue.id)

    def _maybe_offer_resize(
        self, filename: str, width: int, height: int, is_image: bool
    ) -> tuple[str, tuple[int, int] | None]:
        dlg = ResizeMediaDialog(filename, width, height, is_image, self)
        dlg.exec()
        if dlg.choice == "resize":
            return "resize", dlg.target_resolution()
        return dlg.choice, None

    def _on_image_file_chosen(self, cue: ImageCue, path_str: str) -> None:
        p = Path(path_str)
        probe = probe_media(p)
        if exceeds_1080p(probe.width, probe.height):
            choice, target_res = self._maybe_offer_resize(p.name, probe.width, probe.height, is_image=True)
            if choice == "resize" and target_res is not None:
                project_root = self._show_path.parent if self._show_path else None
                ok, out_p, msg = resize_image_file(p, project_root=project_root, max_size=target_res)
                if ok and out_p is not None:
                    cue.file_path = self._stored_media_path(out_p)
                    self.cue_model.refresh_cue(cue.id)
                    self.surface_editor.bind_cue(cue)
                else:
                    QMessageBox.warning(self, "Image Resize Failed", msg)

    def _on_video_file_chosen(self, cue: VideoCue, path_str: str) -> None:
        p = Path(path_str)
        probe = probe_media(p)
        if not probe.compatible:
            choice = self._prompt_incompatible_codec(p.name, probe.reason)
            if choice == "cancel":
                return
            cue.file_path = self._stored_media_path(p)
            cue.name = p.stem
            cue.duration_ms = probe.duration_ms
            self.cue_model.refresh_cue(cue.id)
            if choice == "reencode":
                self._reencode_video_cue(cue, source_override=p)
            return
        cue.file_path = self._stored_media_path(p)
        cue.name = p.stem
        if probe.duration_ms > 0:
            cue.duration_ms = probe.duration_ms
            cue.end_time_ms = probe.duration_ms
        self.cue_model.refresh_cue(cue.id)
        if exceeds_1080p(probe.width, probe.height):
            choice, target_res = self._maybe_offer_resize(p.name, probe.width, probe.height, is_image=False)
            if choice == "resize" and target_res is not None:
                self._start_video_transcode(cue, p, resolution=target_res)

    def _prompt_incompatible_codec(self, filename: str, reason: str) -> str:
        box = QMessageBox(self)
        box.setWindowTitle("Hardware Codec Compatibility Warning")
        box.setIcon(QMessageBox.Warning)
        box.setText(f"'{filename}' may not play smoothly on 2012 Mac mini (Intel HD 4000).")
        box.setInformativeText(f"{reason}\n\nWould you like ShowCue to re-encode it to 8-bit H.264 MP4 now?")
        reencode_btn = box.addButton("Re-encode to H.264 MP4", QMessageBox.AcceptRole)
        keep_btn = box.addButton("Import Anyway", QMessageBox.ActionRole)
        cancel_btn = box.addButton("Skip", QMessageBox.RejectRole)
        box.setDefaultButton(reencode_btn)
        box.exec()
        clicked = box.clickedButton()
        if clicked == reencode_btn:
            return "reencode"
        if clicked == keep_btn:
            return "keep"
        return "cancel"

    def _reencode_video_cue(self, cue: VideoCue, source_override: Path | None = None) -> None:
        project_root = self._show_path.parent if self._show_path else None
        src = source_override or resolve_media_path(cue.file_path, project_root)
        if src is None or not src.exists():
            QMessageBox.warning(self, "Missing File", "Cannot locate source video file to re-encode.")
            return

        opts_dlg = ReencodeOptionsDialog(src.name, self)
        if opts_dlg.exec() != QDialog.Accepted:
            return
        resolution, crf, deint = opts_dlg.selected_options()
        self._start_video_transcode(cue, src, resolution=resolution, crf=crf, deinterlace=deint)

    def _start_video_transcode(
        self,
        cue: VideoCue,
        src: Path,
        resolution: tuple[int, int] | None = None,
        crf: int = 18,
        deinterlace: bool = False,
    ) -> None:
        project_root = self._show_path.parent if self._show_path else None
        dlg = QProgressDialog(f"Re-encoding {src.name} to 8-bit H.264 MP4...", None, 0, 0, self)
        dlg.setWindowTitle("FFmpeg H.264 Transcode")
        dlg.setWindowModality(Qt.WindowModal)
        dlg.setMinimumDuration(0)
        dlg.show()
        self._active_progress_dlg = dlg

        def _done(ok: bool, out_path: Path | None, msg: str) -> None:
            self._transcode_finished.emit(ok, str(out_path) if out_path else "", msg, cue)

        transcode_to_h264_async(
            src,
            on_done=_done,
            project_root=project_root,
            resolution=resolution,
            crf=crf,
            deinterlace=deinterlace,
        )

    def _on_transcode_finished(self, ok: bool, out_path_str: str, msg: str, cue: VideoCue) -> None:
        if self._active_progress_dlg is not None:
            self._active_progress_dlg.close()
            self._active_progress_dlg = None
        if ok and out_path_str:
            out_p = Path(out_path_str)
            cue.file_path = self._stored_media_path(out_p)
            probe = probe_media(out_p)
            if probe.duration_ms > 0:
                cue.duration_ms = probe.duration_ms
                cue.end_time_ms = probe.duration_ms
            self.cue_model.refresh_cue(cue.id)
            self.surface_editor.bind_cue(cue)
            self.statusBar().showMessage(f"Re-encoded {out_p.name} for HD 4000 VA-API", 5000)
        else:
            QMessageBox.critical(self, "Re-encode Failed", msg)

    def _on_retarget_cue(self, src_id: str, tgt_id: str) -> None:
        if self.engine.show.settings.show_locked:
            self.show_lock_toast()
            return
        src = self.engine.show.get_cue(src_id)
        tgt = self.engine.show.get_cue(tgt_id)
        if src is None or tgt is None:
            return
        src.target_cue_id = tgt.id
        self.cue_model.refresh_cue(src.id)
        sel = self._selected_cue()
        if sel is not None and sel.id == src.id:
            self._sync_inspector_to_cue(src)
        self.statusBar().showMessage(f"Targeted '{src.name}' → {tgt.number}: {tgt.name}", 3000)

    def _copy_selected_cues(self) -> None:
        from dataclasses import asdict

        sel_rows = sorted({i.row() for i in self.cue_table.selectionModel().selectedRows()}) if self.cue_table.selectionModel() else []
        cues = [self.cue_model.cue_at(r) for r in sel_rows]
        self._copied_cues = [asdict(c) for c in cues if c is not None]
        if self._copied_cues:
            self.statusBar().showMessage(f"Copied {len(self._copied_cues)} cue(s)", 2000)

    def _paste_copied_cues(self) -> None:
        import copy
        import uuid
        from core.show_model import cue_from_dict

        if self.engine.show.settings.show_locked:
            self.show_lock_toast()
            return
        copied = getattr(self, "_copied_cues", [])
        if not copied:
            return
        idx = self.cue_table.currentIndex()
        insert_pos = (idx.row() + 1) if idx.isValid() else len(self.engine.show.cues)
        for offset, raw in enumerate(copied):
            d = copy.deepcopy(raw)
            d["id"] = str(uuid.uuid4())
            d["number"] = self.engine.show.next_cue_number()
            d["name"] = self.engine.show.unique_cue_name(str(d.get("name", "Cue")))
            new_cue = cue_from_dict(d)
            self.undo_stack.push(InsertCueCommand(self.cue_model, self.engine, new_cue, insert_pos + offset))
        self.statusBar().showMessage(f"Pasted {len(copied)} cue(s)", 2000)

    def _add_cue(self, cue_type: str) -> None:
        if self.engine.show.settings.show_locked:
            self.show_lock_toast()
            return
        sel = self._selected_cue()
        num = self.engine.show.next_cue_number()
        u = self.engine.show.unique_cue_name
        builders = {
            "light": lambda: LightCue(number=num, name=u(f"Light Cue {num or 'New'}")),
            "chase": lambda: ChaseCue(number=num, name=u(f"Chase {num or 'New'}")),
            "audio": lambda: AudioCue(number=num, name=u(f"Audio Cue {num or 'New'}")),
            "video": lambda: VideoCue(number=num, name=u(f"Video Cue {num or 'New'}")),
            "image": lambda: ImageCue(number=num, name=u(f"Image Cue {num or 'New'}")),
            "text": lambda: TextCue(number=num, name=u(f"Text Cue {num or 'New'}")),
            "group": lambda: GroupCue(number=num, name=u(f"Group {num or 'New'}")),
            "start": lambda: StartCue(number=num, name=u(f"Start Cue {num or 'New'}")),
            "fade": lambda: FadeCue(number=num, name=u(f"Fade Cue {num or 'New'}")),
            "devamp": lambda: DevampCue(number=num, name=u(f"Devamp Cue {num or 'New'}")),
            "load": lambda: LoadCue(number=num, name=u(f"Load Cue {num or 'New'}")),
            "stop": lambda: StopCue(number=num, name=u(f"Stop Cue {num or 'New'}")),
            "goto": lambda: GotoCue(number=num, name=u(f"Goto Cue {num or 'New'}")),
            "wait": lambda: WaitCue(number=num, name=u(f"Wait {num or 'New'}")),
            "osc": lambda: OscCue(number=num, name=u(f"OSC {num or 'New'}")),
            "memo": lambda: MemoCue(number=num, name=u(f"Memo {num or 'New'}")),
        }
        cue = builders.get(cue_type, lambda: MemoCue(number=num, name=u(f"Cue {num or 'New'}")))()
        st = self.engine.show.settings
        cue.follow_mode = st.default_follow_by_type.get(cue_type, st.default_follow_mode)
        if isinstance(cue, FadeCue):
            cue.fade_duration_ms = st.default_fade_ms
            cue.duration_ms = st.default_fade_ms
            cue.fade_curve = st.default_fade_curve
            cue.audio_volume_db = st.default_fade_audio_db
            cue.video_opacity = st.default_fade_video_opacity
            cue.stop_target_when_done = st.default_fade_stop
        elif isinstance(cue, AudioCue):
            cue.gain_db = st.default_audio_gain_db
            cue.fade_in_ms = st.default_audio_fade_in_ms
            cue.fade_out_ms = st.default_audio_fade_out_ms
        elif isinstance(cue, LightCue):
            cue.fade_time_ms = st.default_light_fade_ms
            cue.duration_ms = st.default_light_fade_ms
        if cue_type in ("start", "fade", "devamp", "load", "stop", "goto") and sel is not None:
            cue.target_cue_id = sel.id
        insert_idx = len(self.engine.show.cues)
        self.undo_stack.push(InsertCueCommand(self.cue_model, self.engine, cue, insert_idx))
        self.cue_table.selectRow(insert_idx)

    def _delete_selected(self) -> None:
        if self.engine.show.settings.show_locked:
            return
        sel = self.cue_table.selectionModel()
        rows = sorted({idx.row() for idx in sel.selectedRows()}) if sel else []
        cues: list[BaseCue] = []
        for r in rows:
            c = self.cue_model.cue_at(r)
            if c is not None and c not in cues:
                cues.append(c)
        if not cues:
            cur = self._selected_cue()
            if cur is not None:
                cues = [cur]
        if not cues:
            return

        entries: list[tuple[BaseCue, int, list[str]]] = []
        for c in cues:
            idx = self.engine.show.cue_index(c.id)
            gids = [
                g.id
                for g in self.engine.show.cues
                if isinstance(g, GroupCue) and c.id in g.children
            ]
            if idx >= 0:
                entries.append((c, idx, gids))
        if entries:
            self.undo_stack.push(DeleteCueCommand(self.cue_model, self.engine, entries))

    def _export_show_bundle_dialog(self) -> None:
        safe_base = "".join(
            ch if ch not in '<>:"/\\|?*' else "_"
            for ch in (self.engine.show.show_name or "show")
        ).strip(" .") or "show"
        default_name = f"{safe_base.replace(' ', '_')}_bundle.zip"
        path, _ = QFileDialog.getSaveFileName(self, "Export Show Bundle (.zip)", default_name, "Zip Archive (*.zip)")
        if not path:
            return
        try:
            count, missing = self.export_show_bundle(Path(path), return_missing=True)
        except Exception as exc:
            QMessageBox.critical(self, "Export Failed", f"Could not export show bundle:\n{exc}")
            return
        if missing:
            preview = "\n".join(f"• {m}" for m in missing[:10])
            if len(missing) > 10:
                preview += f"\n…and {len(missing) - 10} more."
            QMessageBox.warning(
                self,
                "Missing Media Files",
                f"Exported bundle with {count} media file(s), but {len(missing)} referenced file(s) were not found:\n\n{preview}",
            )
        self.statusBar().showMessage(f"Exported show bundle with {count} media file(s) -> {Path(path).name}", 5000)

    def export_show_bundle(self, zip_path: Path, return_missing: bool = False):
        """Export a portable .zip bundle containing show.cueshow + all referenced media files."""
        import copy
        import json
        import tempfile
        from core.show_model import show_to_dict

        root = self._show_path.parent if self._show_path else None
        bundled_show = copy.deepcopy(self.engine.show)
        copied_files = 0
        seen_names: set[str] = set()
        missing: list[str] = []

        safe_show_name = "".join(
            ch if ch not in '<>:"/\\|?*' else "_"
            for ch in (bundled_show.show_name or "show")
        ).strip(" .") or "show"

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            media_dir = tmp_dir / "media"
            for cue in bundled_show.cues:
                if not cue.file_path:
                    continue
                src = resolve_media_path(cue.file_path, root)
                if src is not None and src.exists():
                    media_dir.mkdir(parents=True, exist_ok=True)
                    dest_name = src.name
                    if dest_name in seen_names:
                        dest_name = f"{cue.id[:8]}_{src.name}"
                    seen_names.add(dest_name)
                    shutil.copy2(src, media_dir / dest_name)
                    cue.file_path = f"media/{dest_name}"
                    copied_files += 1
                else:
                    missing.append(f"{cue.name or cue.number or cue.id[:6]}: {cue.file_path}")

            show_file = tmp_dir / f"{safe_show_name}.cueshow"
            show_file.write_text(json.dumps(show_to_dict(bundled_show), indent=2), encoding="utf-8")

            zip_path.parent.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.write(show_file, arcname=show_file.name)
                if media_dir.exists():
                    for mf in media_dir.iterdir():
                        zf.write(mf, arcname=f"media/{mf.name}")
        return (copied_files, missing) if return_missing else copied_files

    def _jump_to_cue_dialog(self) -> None:
        text, ok = QInputDialog.getText(self, "Jump to Cue", "Cue Number:")
        if ok and text.strip():
            cid = self.engine.jump_to_cue_number(text.strip())
            if cid:
                row = self.cue_model.row_for_cue(cid)
                if row >= 0:
                    self.cue_table.selectRow(row)

    def _toggle_inspector_panel(self, hidden: bool) -> None:
        self._inspector_frame.setVisible(not hidden)
        self.toggle_inspector_btn.setText("▸ Inspector" if hidden else "▾ Inspector")

    def _open_settings_dialog(self) -> None:
        if getattr(self, "_settings_dlg", None) is None:
            self._settings_dlg = ShowSettingsDialog(self.engine.show, self)

            def _on_applied() -> None:
                self.artnet.configure_from_show(self.engine.show)
                self.auto_num_chk.setChecked(self.engine.show.settings.auto_number_cues)
                root = self._show_path.parent if self._show_path else None
                self.audio_inspector.bind_show(self.engine.show, project_root=root)
                sel = self._selected_cue()
                if isinstance(sel, OscCue):
                    self._sync_inspector_to_cue(sel)

            self._settings_dlg.settings_applied.connect(_on_applied)
            self._settings_dlg.settings_applied.connect(self._schedule_preflight)
        self._settings_dlg.show()
        self._settings_dlg.raise_()
        self._settings_dlg.activateWindow()

    def _open_help_dialog(self) -> None:
        if getattr(self, "_help_dlg", None) is None:
            from ui.help_dialog import HelpDialog

            self._help_dlg = HelpDialog(self)
        self._help_dlg.show()
        self._help_dlg.raise_()
        self._help_dlg.activateWindow()
        self._help_dlg.focus_search()

    def _open_about_dialog(self) -> None:
        QMessageBox.about(
            self,
            "About QCue for Windows",
            "<b>QCue for Windows</b> (v0.1.12)<br><br>"
            "Live show control with native WASAPI audio DSP, Qt Multimedia video &amp; projection mapping, "
            "40 Hz Art-Net DMX lighting, Followspot / Joystick control, OSC/MIDI, and LAN Web Remote.<br><br>"
            "License: GNU General Public License v3.0 (GPL-3.0-or-later)<br>"
            "<a href='https://github.com/DanteDante0/QCue-Windows'>github.com/DanteDante0/QCue-Windows</a>",
        )

    def _schedule_preflight(self) -> None:
        if hasattr(self, "_preflight_timer") and not self._preflight_timer.isActive():
            self._preflight_timer.start()

    def _run_passive_preflight(self) -> None:
        if not hasattr(self, "preflight_status_btn"):
            return
        root = self._show_path.parent if self._show_path else None
        screens = len(QApplication.screens())
        issues = run_preflight(
            self.engine.show,
            project_root=root,
            available_display_count=screens,
            probe_codecs=False,
        )
        err, warn, _info = summarize_issues(issues)
        if err > 0 and warn > 0:
            self.preflight_status_btn.setText(f"⚠ {err} err, {warn} warn")
            color = "#f08080"
        elif err > 0:
            self.preflight_status_btn.setText(f"⚠ {err} error{'s' if err != 1 else ''}")
            color = "#f08080"
        elif warn > 0:
            self.preflight_status_btn.setText(f"⚠ {warn} warning{'s' if warn != 1 else ''}")
            color = "#e3b341"
        else:
            self.preflight_status_btn.setText("✓ All Systems OK")
            color = "#7fb896"
        self.preflight_status_btn.setStyleSheet(
            f"QPushButton {{ background: transparent; color: {color}; border: none; "
            "padding: 2px 8px; font-size: 11px; font-weight: 600; }"
            "QPushButton:hover { text-decoration: underline; }"
        )

    def _open_preflight_dialog(self) -> None:
        root = self._show_path.parent if self._show_path else None
        screens = len(QApplication.screens())
        issues = run_preflight(self.engine.show, project_root=root, available_display_count=screens, probe_codecs=True)
        err, warn, info = summarize_issues(issues)
        self._run_passive_preflight()
        lines = [f"[{i.severity.upper()}] Cue {i.cue_number}: {i.message}" for i in issues]
        body = "\n".join(lines) if lines else "All preflight checks passed."
        QMessageBox.information(
            self,
            f"Pre-Show Preflight ({err} errors, {warn} warnings, {info} info)",
            body,
        )

    def _pause_sidebar_all(self) -> None:
        active_ids = self.engine.active_cue_ids()
        if not active_ids:
            return
        running_ids = [cid for cid in active_ids if self.engine.get_runtime(cid).state == CueState.RUNNING]
        if running_ids:
            for cid in running_ids:
                self.engine.pause_resume_cue(cid)
        else:
            for cid in active_ids:
                if self.engine.get_runtime(cid).state == CueState.PAUSED:
                    self.engine.pause_resume_cue(cid)

    def _resolve_fade_preview_target(self, cue: FadeCue) -> BaseCue | None:
        t = self.engine.show.get_cue(cue.target_cue_id)
        if isinstance(t, GroupCue):
            for cid in t.children:
                child = self.engine.show.get_cue(cid)
                if isinstance(child, (VideoCue, ImageCue, TextCue, AudioCue)):
                    return child
        return t

    def _bind_fade_cue_targets(self, cue: FadeCue, switch_tab: bool = False) -> None:
        target = self._resolve_fade_preview_target(cue)
        if isinstance(target, (VideoCue, ImageCue, TextCue)):
            proxy = copy.deepcopy(target)
            vp = dict(cue.video_params or {})
            if "opacity" not in vp and cue.video_opacity is not None:
                vp["opacity"] = float(cue.video_opacity)
            for k in (
                "opacity", "scale_x", "scale_y", "translate_x", "translate_y",
                "rotation_deg", "flip_h", "flip_v", "crop_top", "crop_bottom",
                "crop_left", "crop_right",
            ):
                if k in vp:
                    setattr(proxy, k, vp[k])
            cfx = dict(getattr(proxy, "color_fx", None) or {})
            for k in ("bw", "sepia", "invert", "colorize", "colorize_color", "brightness", "contrast", "gamma", "gain"):
                if k in vp:
                    cfx[k] = vp[k]
            proxy.color_fx = cfx
            self.surface_editor.bind_cue(proxy)
            if isinstance(target, VideoCue):
                ap = dict(cue.audio_params or {})
                if "gain_db" in ap:
                    proxy.gain_db = float(ap["gain_db"])
                elif cue.audio_volume_db is not None:
                    proxy.gain_db = float(cue.audio_volume_db)
                if "mix_sends" in ap:
                    proxy.mix_sends = copy.deepcopy(ap["mix_sends"])
                self.audio_inspector.bind_cue(proxy)
            else:
                self.audio_inspector.bind_cue(None)
            if switch_tab:
                self.inspector_tabs.setCurrentWidget(self.surface_editor)
        elif isinstance(target, AudioCue):
            proxy = copy.deepcopy(target)
            ap = dict(cue.audio_params or {})
            if "gain_db" in ap:
                proxy.gain_db = float(ap["gain_db"])
            elif cue.audio_volume_db is not None:
                proxy.gain_db = float(cue.audio_volume_db)
            if "mix_sends" in ap:
                proxy.mix_sends = copy.deepcopy(ap["mix_sends"])
            self.audio_inspector.bind_cue(proxy)
            self.surface_editor.bind_cue(None)
            if switch_tab:
                self.inspector_tabs.setCurrentWidget(self.audio_inspector)
        else:
            self.audio_inspector.bind_cue(None)
            self.surface_editor.bind_cue(None)
            if switch_tab:
                self.inspector_tabs.setCurrentWidget(self.basics_tab)

    def _on_audio_cue_modified(self) -> None:
        sel = self._selected_cue()
        c = self.audio_inspector.current_cue
        if isinstance(sel, FadeCue) and c is not None:
            sel.audio_params = {
                "gain_db": float(getattr(c, "gain_db", 0.0)),
                "mix_sends": copy.deepcopy(list(getattr(c, "mix_sends", None) or [])),
            }
            sel.audio_volume_db = sel.audio_params["gain_db"]
            self.cue_model.refresh_cue(sel.id)
            self._commit_cue_inspector_undo(sel, "Edit Fade Audio")
            return
        if c is not None:
            self.cue_model.refresh_cue(c.id)
            self._commit_cue_inspector_undo(c, "Edit Audio & DSP")
        else:
            self.cue_model.refresh_all()

    def _on_visual_cue_modified(self) -> None:
        c = self._selected_cue()
        sc = self.surface_editor._cue
        if isinstance(c, FadeCue) and sc is not None:
            vp: dict[str, Any] = {}
            for k in (
                "opacity", "scale_x", "scale_y", "translate_x", "translate_y",
                "rotation_deg", "flip_h", "flip_v", "crop_top", "crop_bottom",
                "crop_left", "crop_right",
            ):
                vp[k] = getattr(sc, k)
            cfx = dict(getattr(sc, "color_fx", None) or {})
            for k in ("bw", "sepia", "invert", "colorize", "colorize_color", "brightness", "contrast", "gamma", "gain"):
                if k in cfx:
                    vp[k] = cfx[k]
            c.video_params = vp
            c.video_opacity = float(vp["opacity"])
            self.cue_model.refresh_cue(c.id)
            self._commit_cue_inspector_undo(c, "Edit Fade Visual")
            return
        if c is not None:
            self.cue_model.refresh_cue(c.id)
            self._commit_cue_inspector_undo(c, "Edit Video / Surface")
        else:
            self.cue_model.refresh_all()
        self._commit_patch_undo("Edit Surface")

    def _on_light_show_modified(self) -> None:
        self._commit_patch_undo("Edit Light Patch")
        c = self._selected_cue()
        if isinstance(c, LightCue):
            self.cue_model.refresh_cue(c.id)
            self._commit_cue_inspector_undo(c, "Edit Light Cue")

    def _on_record_light_cue(
        self,
        fixture_states: dict[str, Any],
        fade_ms: int,
        fade_curve: str,
        custom_name: str = "",
    ) -> None:
        if self.engine.show.settings.show_locked:
            self.show_lock_toast()
            return
        num = self.engine.show.next_cue_number()
        u = self.engine.show.unique_cue_name
        cue_name = u(custom_name) if custom_name.strip() else u(f"Light Cue {num or 'New'}")
        st = self.engine.show.settings
        eff_fade = int(fade_ms) if int(fade_ms) > 0 else int(st.default_light_fade_ms)
        cue = LightCue(
            number=num,
            name=cue_name,
            fade_time_ms=eff_fade,
            fade_curve=str(fade_curve or "linear"),
            duration_ms=eff_fade,
            joystick_armed=bool(self.light_inspector.joy_arm_btn.isChecked()),
            fixture_states=copy.deepcopy(fixture_states),
        )
        matched_color = getattr(self.light_inspector, "last_recorded_row_color", None)
        if matched_color:
            cue.row_color = matched_color
        cue.follow_mode = st.default_follow_by_type.get("light", st.default_follow_mode)
        sel = self._selected_cue()
        insert_pos = len(self.engine.show.cues)
        if sel is not None:
            for i, c in enumerate(self.engine.show.cues):
                if c.id == sel.id:
                    insert_pos = i + 1
                    break
        self.undo_stack.push(InsertCueCommand(self.cue_model, self.engine, cue, insert_pos))
        row = self.cue_model.row_for_cue(cue.id)
        if row >= 0:
            self.cue_table.selectRow(row)
            self._sync_inspector_to_cue(cue)
        self.statusBar().showMessage(f"Recorded Light Cue {cue.number or cue.name}", 2500)

    def _on_update_light_cue(self, cue_obj: object) -> None:
        if not isinstance(cue_obj, LightCue):
            return
        self.cue_model.refresh_cue(cue_obj.id)
        self._commit_cue_inspector_undo(cue_obj, "Update Light Cue")
        self.statusBar().showMessage(f"Updated Light Cue {cue_obj.number or cue_obj.name}", 2500)

    def _on_record_chase_cue(
        self,
        steps: list[Any],
        step_duration_ms: int,
        crossfade_ms: int,
        fade_curve: str,
        custom_name: str = "",
    ) -> None:
        if self.engine.show.settings.show_locked:
            self.show_lock_toast()
            return
        num = self.engine.show.next_cue_number()
        u = self.engine.show.unique_cue_name
        cue_name = u(custom_name) if custom_name.strip() else u(f"Chase {num or 'New'}")
        cue = ChaseCue(
            number=num,
            name=cue_name,
            step_duration_ms=max(0, int(step_duration_ms)),
            crossfade_ms=max(0, int(crossfade_ms)),
            fade_curve=str(fade_curve or "linear"),
            duration_ms=0,
            steps=copy.deepcopy(list(steps)),
        )
        st = self.engine.show.settings
        cue.follow_mode = st.default_follow_by_type.get("chase", st.default_follow_mode)
        sel = self._selected_cue()
        insert_pos = len(self.engine.show.cues)
        if sel is not None:
            for i, c in enumerate(self.engine.show.cues):
                if c.id == sel.id:
                    insert_pos = i + 1
                    break
        self.undo_stack.push(InsertCueCommand(self.cue_model, self.engine, cue, insert_pos))
        row = self.cue_model.row_for_cue(cue.id)
        if row >= 0:
            self.cue_table.selectRow(row)
            self._sync_inspector_to_cue(cue)
        self.statusBar().showMessage(f"Recorded Chase Cue {cue.number or cue.name}", 2500)

    def _on_update_chase_cue(self, cue_obj: object) -> None:
        if not isinstance(cue_obj, ChaseCue):
            return
        self.cue_model.refresh_cue(cue_obj.id)
        self._commit_cue_inspector_undo(cue_obj, "Update Chase Cue")
        self.statusBar().showMessage(f"Updated Chase Cue {cue_obj.number or cue_obj.name}", 2500)

    def _capture_patch_snapshot(self) -> dict[str, Any]:
        s = self.engine.show
        return {
            "patch": copy.deepcopy(s.patch),
            "fixture_groups": copy.deepcopy(s.fixture_groups),
            "custom_profiles": copy.deepcopy(s.custom_profiles),
            "surfaces": copy.deepcopy(s.surfaces),
            "zones": copy.deepcopy(s.zones),
            "chase_presets": copy.deepcopy(s.chase_presets),
        }

    def _commit_cue_inspector_undo(self, cue: BaseCue, label: str = "Edit Inspector") -> None:
        if self._restoring_undo:
            return
        before = self._cue_snapshots.get(cue.id)
        after = copy.deepcopy(cue)
        if before is None:
            self._cue_snapshots[cue.id] = after
            return
        if before != after:
            self._cue_snapshots[cue.id] = after
            self.undo_stack.push(CueSnapshotCommand(self, cue.id, before, after, label))

    def _commit_patch_undo(self, label: str = "Edit Patch") -> None:
        if self._restoring_undo:
            return
        before = self._patch_snapshot
        after = self._capture_patch_snapshot()
        if not before:
            self._patch_snapshot = after
            return
        if before != after:
            self._patch_snapshot = after
            self.undo_stack.push(ShowPatchSnapshotCommand(self, before, after, label))

    def _on_tick(self) -> None:
        self.osc_midi.drain_into_engine(self.engine)
        if hasattr(self, "joystick"):
            self.joystick.tick()
        self.engine.tick()
        self.cue_model.refresh_status_column()
        self._refresh_active_sidebar()

        play_cue = self.audio_inspector.current_cue or self._selected_cue()
        if isinstance(play_cue, (AudioCue, VideoCue)):
            st = self.engine.get_state(play_cue.id)
            if (
                self._prev_play_state == (play_cue.id, CueState.RUNNING)
                and st == CueState.LOADED
                and not self.audio_inspector.waveform._scrubbing
            ):
                end_ms = float(getattr(play_cue, "end_time_ms", 0) or getattr(play_cue, "duration_ms", 0) or 0)
                if end_ms > 0:
                    self.audio_inspector.waveform.set_playhead_ms(end_ms)
            self._prev_play_state = (play_cue.id, st)
            if st == CueState.RUNNING and not self.audio_inspector.waveform._scrubbing:
                if isinstance(play_cue, AudioCue):
                    self.audio_inspector.waveform.set_playhead_ms(self.audio.query_position_ms(play_cue.id))
                else:
                    pos = self.audio.query_position_ms(play_cue.id)
                    if pos <= 0.0:
                        rt = self.engine.get_runtime(play_cue.id)
                        rate = max(0.1, float(play_cue.playback_rate or 1.0))
                        pos = float(play_cue.start_time_ms) + float(rt.elapsed_ms(self.engine._clock_ns())) * rate
                    self.audio_inspector.waveform.set_playhead_ms(pos)
        else:
            self._prev_play_state = None
        self.surface_editor.preview_widget.update()
        if self.stage_window is not None and self.stage_window.isVisible():
            self.stage_window.update()
        if self.audition_stage_window is not None and self.audition_stage_window.isVisible():
            self.audition_stage_window.update()

        if self.artnet.last_error:
            self.artnet_led.setText("● Art-Net ERR")
            self.artnet_led.setStyleSheet("color: #FF3B30; font-weight: 700;")
        else:
            self.artnet_led.setText(f"● 40Hz Art-Net ({self.artnet.packets_sent})")
            self.artnet_led.setStyleSheet("color: #50C878; font-weight: 700;")

    def _focus_joystick_tab(self) -> None:
        self.inspector_tabs.setCurrentWidget(self.light_inspector)
        if hasattr(self.light_inspector, "_left_tabs") and self.light_inspector.joystick_panel is not None:
            self.light_inspector._left_tabs.setCurrentWidget(self.light_inspector.joystick_panel)

    def _update_joystick_status_indicator(self) -> None:
        if not hasattr(self, "joystick_status_btn") or not hasattr(self, "joystick"):
            return
        prev_active = getattr(self, "_joy_prev_any_active", False)
        now_active = bool(self.joystick.any_active)
        self._joy_prev_any_active = now_active
        if prev_active and not now_active and hasattr(self, "light_inspector"):
            self.light_inspector._load_selected_fixture_into_controls()
        if self.joystick.has_manual_override:
            ov_names = self.joystick.overridden_slot_names
            if len(ov_names) == 1:
                ov_txt = f"● OVERRIDE: {ov_names[0]}"
            elif ov_names:
                ov_txt = f"● OVERRIDE: {', '.join(ov_names[:2])}" + (f" +{len(ov_names) - 2}" if len(ov_names) > 2 else "")
            else:
                ov_txt = "● JOYSTICK OVERRIDE"
            self.joystick_status_btn.setText(ov_txt)
            self.joystick_status_btn.setStyleSheet(
                "QPushButton { background-color: #D97706; color: #111111; border: 1px solid #FBBF24; "
                "border-radius: 4px; padding: 2px 8px; font-size: 11px; font-weight: 700; }"
            )
        elif self.joystick.cue_armed:
            self.joystick_status_btn.setText("● Spot Armed (Cue)")
            self.joystick_status_btn.setStyleSheet(
                "QPushButton { background-color: #1E5631; color: #D7F5DF; border: 1px solid #50C878; "
                "border-radius: 4px; padding: 2px 8px; font-size: 11px; font-weight: 700; }"
            )
        else:
            self.joystick_status_btn.setText("Joystick: Disarmed")
            self.joystick_status_btn.setStyleSheet(
                "QPushButton { background: transparent; color: #7C8780; border: 1px solid #2A322C; "
                "border-radius: 4px; padding: 2px 8px; font-size: 11px; font-weight: 600; }"
            )

    def _refresh_active_sidebar(self) -> None:
        active_ids = list(self.engine.active_cue_ids())
        active_special_ids = list(self.engine.active_special_lx_ids())
        now = self.engine._clock_ns()

        def _fmt_timer(ms: int) -> str:
            sec = max(0, int(ms)) // 1000
            m, s = divmod(sec, 60)
            return f"{m:02d}:{s:02d}"

        combined_keys: list[tuple[str, str]] = (
            [("cue", cid) for cid in active_ids]
            + [("special", sid) for sid in active_special_ids]
        )
        existing_keys = [
            self.active_list.item(i).data(Qt.UserRole)
            for i in range(self.active_list.count())
        ]
        if existing_keys != combined_keys:
            cur_item = self.active_list.currentItem()
            selected_key = cur_item.data(Qt.UserRole) if cur_item is not None else None
            self.active_list.clear()
            for kind, cid in combined_keys:
                if kind == "cue":
                    cue = self.engine.show.get_cue(cid)
                    if not cue:
                        continue
                    tip_name = cue.name
                    lbl_style = "color: #e8eaed; background: transparent; border: none;"
                    stop_tip = f"Stop {tip_name}"
                    stop_cb = lambda _c=False, c=cid: self.engine.fade_stop_cue(c)
                else:
                    sp = self.engine.show.get_special_lx(cid)
                    if not sp:
                        continue
                    tip_name = sp.name
                    lbl_style = "color: #f0c96a; font-weight: 600; background: transparent; border: none;"
                    stop_tip = f"Toggle OFF Special LX: {tip_name}"
                    stop_cb = lambda _c=False, s=cid: self.engine.deactivate_special_lx(s, source="manual_override")
                item = QListWidgetItem()
                item.setData(Qt.UserRole, (kind, cid))
                row_w = QWidget()
                row_l = QHBoxLayout(row_w)
                row_l.setContentsMargins(6, 2, 4, 2)
                row_l.setSpacing(6)
                lbl = QLabel()
                lbl.setObjectName("activeCueLabel")
                lbl.setStyleSheet(lbl_style)
                stop_x = QPushButton("×")
                stop_x.setFixedSize(20, 20)
                stop_x.setCursor(Qt.PointingHandCursor)
                stop_x.setToolTip(stop_tip)
                stop_x.setStyleSheet(
                    "QPushButton { background: transparent; color: #9aa0a6; border: none; "
                    "border-radius: 3px; font-weight: 700; font-size: 13px; padding: 0px; }"
                    "QPushButton:hover { background: #6b2424; color: #ffffff; }"
                )
                stop_x.clicked.connect(stop_cb)
                row_l.addWidget(lbl, 1)
                row_l.addWidget(stop_x, 0)
                item.setSizeHint(row_w.sizeHint())
                self.active_list.addItem(item)
                self.active_list.setItemWidget(item, row_w)
                if selected_key and (kind, cid) == selected_key:
                    self.active_list.setCurrentItem(item)

        has_running = False
        has_paused = False
        for i in range(self.active_list.count()):
            item = self.active_list.item(i)
            key = item.data(Qt.UserRole)
            if not isinstance(key, tuple) or len(key) != 2:
                continue
            kind, cid = key
            if kind == "special":
                sp = self.engine.show.get_special_lx(cid)
                if sp is None:
                    continue
                name = sp.name or "Special LX"
                short_name = (name[:12] + "…") if len(name) > 13 else name
                el_ms = self.engine.special_lx_elapsed_ms(cid, now)
                item.setToolTip(f"Special LX: {sp.name} [ACTIVE — Click × to toggle off]")
                row_w = self.active_list.itemWidget(item)
                if row_w is not None:
                    lbl = row_w.findChild(QLabel, "activeCueLabel")
                    if lbl is not None:
                        lbl.setText(f"★ {short_name}  {_fmt_timer(el_ms)} [SPL]")
                continue

            cue = self.engine.show.get_cue(cid)
            rt = self.engine.get_runtime(cid)
            if not cue:
                continue
            if rt.state == CueState.RUNNING:
                has_running = True
            elif rt.state == CueState.PAUSED:
                has_paused = True
            num = f"{cue.number} " if cue.number else ""
            name = cue.name or ""
            short_name = (name[:14] + "…") if len(name) > 15 else name
            el_ms = int(rt.elapsed_ms(now))
            eff_dur = effective_cue_duration_ms(cue)
            rem_txt = f"-{_fmt_timer(max(0, eff_dur - el_ms))}" if eff_dur > 0 else "-∞"
            item.setToolTip(f"{num}{cue.name} [{rt.state.value}]")
            row_w = self.active_list.itemWidget(item)
            if row_w is not None:
                lbl = row_w.findChild(QLabel, "activeCueLabel")
                if lbl is not None:
                    lbl.setText(f"{num}{short_name}  {_fmt_timer(el_ms)} / {rem_txt}")

        if has_running:
            self.sb_pause_btn.setText("Pause All")
        elif has_paused:
            self.sb_pause_btn.setText("Resume All")
        else:
            self.sb_pause_btn.setText("Pause / Resume All")

        debounce_ms = max(0, int(getattr(self.engine.show.settings, "go_debounce_ms", 0) or 0))
        deb_rem_ms = 0.0
        if debounce_ms > 0 and getattr(self.engine, "_last_go_ns", 0):
            el = (now - self.engine._last_go_ns) / 1_000_000.0
            if 0.0 <= el < debounce_ms:
                deb_rem_ms = debounce_ms - el
        if deb_rem_ms > 0.0:
            if not getattr(self, "_go_safety_shown", False):
                self._go_safety_shown = True
                self.go_btn.setStyleSheet(
                    "background-color: #5c4a1e; border: 1px solid #e3b341; color: #ffe082; font-weight: 700;"
                )
            self.go_btn.setText(f"Safety On\n({deb_rem_ms / 1000.0:.1f}s)")
        elif getattr(self, "_go_safety_shown", False):
            self._go_safety_shown = False
            self.go_btn.setStyleSheet("")
            self.go_btn.setText("GO\n[Space]")

    def _show_notice(self, message: str) -> None:
        self.statusBar().showMessage(message, 4000)

    def _update_window_title(self) -> None:
        if self._show_path is not None:
            sname = self.engine.show.show_name
            label = self._show_path.stem if sname in ("", "Untitled Show") else sname
            self.setWindowTitle(f"QCue — {label} ({self._show_path.name})")
        else:
            self.setWindowTitle("QCue — Live Show Control")

    def _open_saved_shows_manager(self) -> None:
        dlg = SavedShowsDialog(self)
        if dlg.exec() == QDialog.Accepted:
            if dlg.selected_path is not None and dlg.selected_path.exists():
                self._show_path = dlg.selected_path
                _remember_recent_show(self._show_path)
                self.engine.set_show(load_show(self._show_path), project_root=self._show_path.parent)
                self._bind_show_to_ui()
            elif dlg.create_new:
                self._show_path = None
                self.engine.set_show(create_default_show(), project_root=None)
                self._bind_show_to_ui()

    def save_current_show(self) -> None:
        if self._show_path is None:
            self._save_show_as_dialog()
            return
        save_show(self.engine.show, self._show_path)
        _remember_recent_show(self._show_path)
        self._saved_snapshot = self._serialize_show_snapshot()
        self._update_window_title()
        self.statusBar().showMessage(f"Saved {self._show_path.name}", 3000)

    def _save_show_as_dialog(self) -> None:
        path, _ = QFileDialog.getSaveFileName(self, "Save ShowCue Project", "", "ShowCue (*.cueshow)")
        if path:
            if not path.endswith(".cueshow"):
                path += ".cueshow"
            self._show_path = Path(path)
            self.save_current_show()

    def _open_show_dialog(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Open ShowCue Project", "", "ShowCue (*.cueshow)")
        if path:
            self._show_path = Path(path)
            _remember_recent_show(self._show_path)
            self.engine.set_show(load_show(self._show_path), project_root=self._show_path.parent)
            self._bind_show_to_ui()

    def _on_undo_index_changed(self, _idx: int) -> None:
        if self._restoring_undo:
            return
        self._schedule_preflight()
        self._actions_since_autosave += 1
        if self._actions_since_autosave >= self.AUTOSAVE_ACTION_INTERVAL:
            self._actions_since_autosave = 0
            self._run_autosave()

    def _run_autosave(self) -> None:
        target = autosave_path(self._show_path) if self._show_path is not None else (Path.home() / ".qcue_untitled.cueshow.autosave")
        save_show(self.engine.show, target)
        self.statusBar().showMessage(f"Autosaved ({self.AUTOSAVE_ACTION_INTERVAL} actions)", 2500)

    def _serialize_show_snapshot(self) -> str:
        import json
        from core.show_model import show_to_dict

        return json.dumps(show_to_dict(self.engine.show), sort_keys=True)

    def _has_unsaved_changes(self) -> bool:
        saved = getattr(self, "_saved_snapshot", None)
        if not saved:
            return False
        return self._serialize_show_snapshot() != saved

    def closeEvent(self, event) -> None:
        has_unsaved = self._has_unsaved_changes()
        has_lights = self.artnet.has_nonzero_channels(ignore_pan_tilt=True)

        if has_unsaved or has_lights:
            dlg = QDialog(self)
            dlg.setWindowTitle("Exit QCue")
            dlg.setMinimumWidth(360)
            vlay = QVBoxLayout(dlg)

            if has_unsaved:
                lbl_unsaved = QLabel("<b>You have unsaved changes.</b>")
                vlay.addWidget(lbl_unsaved)

            zero_chk: QCheckBox | None = None
            keep_pt_chk: QCheckBox | None = None
            if has_lights:
                if has_unsaved:
                    vlay.addSpacing(8)
                lbl_lights = QLabel("<b>One or more lighting channels are still active (non-zero).</b>")
                vlay.addWidget(lbl_lights)
                zero_chk = QCheckBox("Zero out all lights before exiting")
                zero_chk.setChecked(True)
                keep_pt_chk = QCheckBox("Keep Pan/Tilt positions (ignore Pan/Tilt channels)")
                keep_pt_chk.setChecked(True)
                zero_chk.toggled.connect(keep_pt_chk.setEnabled)
                vlay.addWidget(zero_chk)
                vlay.addWidget(keep_pt_chk)

            vlay.addSpacing(10)
            btn_row = QHBoxLayout()
            btn_row.addStretch(1)
            action = {"result": "cancel"}

            cancel_btn = QPushButton("Cancel")
            cancel_btn.clicked.connect(dlg.reject)
            btn_row.addWidget(cancel_btn)

            if has_unsaved:
                discard_btn = QPushButton("Exit Without Saving")
                discard_btn.clicked.connect(lambda: (action.__setitem__("result", "discard"), dlg.accept()))
                save_btn = QPushButton("Save && Exit")
                save_btn.setDefault(True)
                save_btn.clicked.connect(lambda: (action.__setitem__("result", "save"), dlg.accept()))
                btn_row.addWidget(discard_btn)
                btn_row.addWidget(save_btn)
            else:
                exit_btn = QPushButton("Exit")
                exit_btn.setDefault(True)
                exit_btn.clicked.connect(lambda: (action.__setitem__("result", "exit"), dlg.accept()))
                btn_row.addWidget(exit_btn)

            vlay.addLayout(btn_row)
            if dlg.exec() != QDialog.Accepted or action["result"] == "cancel":
                event.ignore()
                return

            if action["result"] == "save":
                self.save_current_show()
                if self._has_unsaved_changes():
                    event.ignore()
                    return

            if zero_chk is not None and zero_chk.isChecked():
                keep_pt = keep_pt_chk.isChecked() if keep_pt_chk is not None else True
                self.artnet.zero_all_lights(ignore_pan_tilt=keep_pt)

        if hasattr(self, "web_remote") and self.web_remote is not None:
            self.web_remote.stop()
        if self.stage_window is not None:
            self.stage_window.close()
        if self.audition_stage_window is not None:
            self.audition_stage_window.close()
        self.osc_midi.stop()
        self.audio.hard_stop_all()
        self.video.hard_blackout()
        self.artnet.stop()
        super().closeEvent(event)
