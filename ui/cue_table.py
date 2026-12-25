"""High-performance Cue Table model, custom status/color delegates, and focus safety."""

from __future__ import annotations

import time
from typing import Callable

from PySide6.QtCore import (
    QAbstractTableModel,
    QMimeData,
    QModelIndex,
    QRect,
    QSettings,
    Qt,
    Signal,
)
from PySide6.QtGui import QBrush, QColor, QDrag, QFont, QPainter, QPen
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QHeaderView,
    QLineEdit,
    QMenu,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QTableView,
)


class HotkeyEdit(QLineEdit):
    """QLineEdit that captures single keys, F-keys, Home/End, and modifier combos directly."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setPlaceholderText("Press a key or combo…")
        self.setToolTip(
            "Press any key, F-key, special key (e.g. Home), or combo (e.g. Ctrl+1). "
            "Backspace clears, Enter confirms."
        )

    def keyPressEvent(self, event) -> None:  # noqa: N802
        key = event.key()
        mods = event.modifiers()
        no_mods = not (mods & (Qt.ControlModifier | Qt.AltModifier | Qt.MetaModifier | Qt.ShiftModifier))
        if key in (Qt.Key_Control, Qt.Key_Shift, Qt.Key_Alt, Qt.Key_Meta, Qt.Key_unknown):
            event.accept()
            return
        if no_mods and key in (Qt.Key_Return, Qt.Key_Enter, Qt.Key_Escape, Qt.Key_Tab, Qt.Key_Backtab):
            super().keyPressEvent(event)
            return
        if no_mods and key in (Qt.Key_Backspace, Qt.Key_Delete):
            self.clear()
            self.editingFinished.emit()
            event.accept()
            return
        parts: list[str] = []
        if mods & Qt.ControlModifier:
            parts.append("Ctrl")
        if mods & Qt.AltModifier:
            parts.append("Alt")
        if mods & Qt.MetaModifier:
            parts.append("Meta")
        if mods & Qt.ShiftModifier:
            parts.append("Shift")
        from PySide6.QtGui import QKeySequence

        base = QKeySequence(key).toString().strip()
        if not base:
            event.accept()
            return
        parts.append(base)
        self.setText("+".join(parts))
        self.editingFinished.emit()
        event.accept()

from core.engine import CueEngine
from core.show_model import (
    BaseCue,
    CueState,
    FollowMode,
    GroupCue,
    GroupMode,
    Show,
    effective_cue_duration_ms,
    normalize_group_mode,
)
from media.transcoder import classify_media_extension


COL_ARMED = 0
COL_NUMBER = 1
COL_NAME = 2
COL_NOTES = 3
COL_TARGET = 4
COL_PRE_WAIT = 5
COL_DURATION = 6
COL_POST_WAIT = 7
COL_FOLLOW = 8
COL_HOTKEY = 9
COL_STATUS = 10

COLUMNS = [
    "",
    "Cue #",
    "Name",
    "Notes",
    "Target / Path",
    "Pre-Wait",
    "Duration",
    "Post-Wait",
    "Follow",
    "Hotkey",
    "Status",
]


def _fmt_ms(ms: int) -> str:
    total_ms = max(0, int(round(ms)))
    m, rem = divmod(total_ms, 60_000)
    s, ms_rem = divmod(rem, 1000)
    return f"{m:02d}:{s:02d}:{ms_rem:03d}"


def _parse_time_to_ms(text: str) -> int | None:
    """Parse MM:SS:mmm, MM:SS.mmm, '<n>ms', or seconds into non-negative milliseconds."""
    s = text.strip().lower()
    if not s:
        return None
    if s.endswith("ms"):
        try:
            return max(0, int(round(float(s[:-2].strip()))))
        except ValueError:
            return None
    if s.endswith("s"):
        s = s[:-1].strip()
    if ":" in s:
        parts = s.replace(".", ":").split(":")
        try:
            if len(parts) == 3:
                mins, secs, ms_p = int(parts[0]), float(parts[1]), float(parts[2].ljust(3, "0")[:3])
                return max(0, int(round(mins * 60_000 + secs * 1000 + ms_p)))
            if len(parts) == 2:
                mins, secs = int(parts[0]), float(parts[1])
                return max(0, int(round(mins * 60_000 + secs * 1000)))
        except ValueError:
            return None
    try:
        return max(0, int(round(float(s) * 1000.0)))
    except ValueError:
        return None


class CueTableModel(QAbstractTableModel):
    """Qt table model wrapping Show.cues and CueEngine live runtime states."""

    cue_edited = Signal(str, str, object, object)  # cue_id, field, old_val, new_val

    def __init__(self, engine: CueEngine, parent=None) -> None:
        super().__init__(parent)
        self._engine = engine
        self._locked = False
        self._visible_rows: list[tuple[BaseCue, int]] = []
        self._rebuild_visible_rows()

    def _rebuild_visible_rows(self) -> None:
        show = self._engine.show
        grouped_child_ids: set[str] = set()
        for c in show.cues:
            if isinstance(c, GroupCue):
                grouped_child_ids.update(c.children)

        rows: list[tuple[BaseCue, int]] = []
        seen_ids: set[str] = set()
        for c in show.cues:
            if c.id in seen_ids:
                continue
            if c.id in grouped_child_ids:
                # Rendered underneath its owning GroupCue
                continue
            seen_ids.add(c.id)
            rows.append((c, 0))
            if isinstance(c, GroupCue) and c.expanded:
                for child_id in c.children:
                    child = show.get_cue(child_id)
                    if child is not None and child.id not in seen_ids:
                        seen_ids.add(child.id)
                        rows.append((child, 1))
        # Safety net: include any orphan referenced IDs if needed
        self._visible_rows = rows

    def set_locked(self, locked: bool) -> None:
        self._locked = bool(locked)

    def refresh_all(self) -> None:
        self.beginResetModel()
        self._rebuild_visible_rows()
        self.endResetModel()

    def row_for_cue(self, cue_id: str | None) -> int:
        if not cue_id:
            return -1
        for idx, (cue, _indent) in enumerate(self._visible_rows):
            if cue.id == cue_id:
                return idx
        return -1

    def indent_at(self, row: int) -> int:
        if 0 <= row < len(self._visible_rows):
            return self._visible_rows[row][1]
        return 0

    def refresh_cue(self, cue_id: str) -> None:
        idx = self.row_for_cue(cue_id)
        if idx >= 0:
            top_left = self.index(idx, 0)
            bottom_right = self.index(idx, len(COLUMNS) - 1)
            self.dataChanged.emit(top_left, bottom_right)

    def refresh_status_column(self) -> None:
        rows = len(self._visible_rows)
        if rows > 0:
            self.dataChanged.emit(
                self.index(0, COL_STATUS),
                self.index(rows - 1, COL_STATUS),
            )

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:
        if parent.isValid():
            return 0
        return len(self._visible_rows)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:
        if parent.isValid():
            return 0
        return len(COLUMNS)

    def headerData(self, section: int, orientation: Qt.Orientation, role: int = Qt.DisplayRole):
        if role == Qt.DisplayRole and orientation == Qt.Horizontal:
            return COLUMNS[section]
        return None

    def cue_at(self, row: int) -> BaseCue | None:
        if 0 <= row < len(self._visible_rows):
            return self._visible_rows[row][0]
        return None

    def flags(self, index: QModelIndex) -> Qt.ItemFlags:
        if not index.isValid():
            return Qt.ItemIsDropEnabled if not self._locked else Qt.NoItemFlags
        base = Qt.ItemIsEnabled | Qt.ItemIsSelectable
        if self._locked:
            return base
        base |= Qt.ItemIsDragEnabled | Qt.ItemIsDropEnabled
        col = index.column()
        if col == COL_ARMED:
            return base | Qt.ItemIsUserCheckable
        if col in (COL_NUMBER, COL_NAME, COL_NOTES, COL_PRE_WAIT, COL_POST_WAIT, COL_FOLLOW, COL_HOTKEY):
            return base | Qt.ItemIsEditable
        if col == COL_DURATION:
            cue = self.cue_at(index.row())
            if cue is not None and not isinstance(cue, GroupCue):
                return base | Qt.ItemIsEditable
        return base

    def supportedDropActions(self) -> Qt.DropActions:
        return Qt.CopyAction | Qt.MoveAction

    def mimeTypes(self) -> list[str]:
        return [CueTableView.INTERNAL_ROW_MIME, "text/uri-list"]

    def data(self, index: QModelIndex, role: int = Qt.DisplayRole):
        if not index.isValid():
            return None
        cue = self.cue_at(index.row())
        if cue is None:
            return None
        col = index.column()
        rt = self._engine.get_runtime(cue.id)
        is_standby = cue.id == self._engine.standby_cue_id

        if role == Qt.UserRole:
            return cue

        if role == Qt.CheckStateRole and col == COL_ARMED:
            return Qt.Checked if cue.armed else Qt.Unchecked

        if role == Qt.BackgroundRole:
            if rt.state == CueState.RUNNING:
                return QColor("#174D2B")
            if rt.state == CueState.PAUSED:
                return QColor("#4A3508")
            if is_standby:
                return QColor("#10243D")
            return None

        if role == Qt.ForegroundRole:
            if not cue.armed:
                return QColor("#5D6B62")
            if rt.state == CueState.ERROR:
                return QColor("#FF3B30")
            if rt.state == CueState.RUNNING:
                return QColor("#50C878")
            if rt.state == CueState.PAUSED:
                return QColor("#FFD166")
            return QColor("#E6ECE8")

        if role == Qt.FontRole:
            if rt.state in (CueState.RUNNING, CueState.PAUSED) or isinstance(cue, GroupCue):
                f = QFont()
                f.setBold(True)
                return f
            return None

        if role == Qt.TextAlignmentRole and col == COL_NUMBER:
            return int(Qt.AlignCenter)

        if role == Qt.DisplayRole or role == Qt.EditRole:
            indent = self.indent_at(index.row())
            if col == COL_NUMBER:
                return f"  {cue.number}" if (indent > 0 and cue.number and role == Qt.DisplayRole) else cue.number
            if col == COL_NAME:
                if role == Qt.EditRole:
                    return cue.name
                if isinstance(cue, GroupCue):
                    return f"     {cue.name}"
                if indent > 0:
                    return f"    └─ {cue.name}"
                return cue.name
            if col == COL_NOTES:
                return cue.notes
            if col == COL_TARGET:
                if isinstance(cue, GroupCue):
                    mode = normalize_group_mode(cue.mode)
                    n_ch = len(cue.children)
                    if mode == GroupMode.PLAYLIST.value:
                        loop_tag = " ↻" if cue.playlist_loop else ""
                        return f"[PLAYLIST{loop_tag} • {n_ch} cue{'s' if n_ch != 1 else ''}]"
                    if mode == GroupMode.FIRE_FIRST_AND_ENTER.value:
                        return f"[START 1ST • {n_ch} cue{'s' if n_ch != 1 else ''}]"
                    return f"[TIMELINE • {n_ch} cue{'s' if n_ch != 1 else ''}]"
                if cue.file_path:
                    return cue.file_path
                if cue.target_cue_id:
                    tgt = self._engine.show.get_cue(cue.target_cue_id)
                    return f"-> {tgt.number}: {tgt.name}" if tgt else f"-> {cue.target_cue_id[:8]}"
                return cue.type.upper()
            if col == COL_PRE_WAIT:
                return _fmt_ms(cue.pre_wait_ms)
            if col == COL_DURATION:
                if isinstance(cue, GroupCue):
                    return _fmt_ms(self._engine.show.group_effective_duration_ms(cue))
                return _fmt_ms(effective_cue_duration_ms(cue))
            if col == COL_POST_WAIT:
                return _fmt_ms(cue.post_wait_ms)
            if col == COL_FOLLOW:
                return cue.follow_mode
            if col == COL_HOTKEY:
                return cue.hotkey or ""
            if col == COL_STATUS:
                return rt.state.value
        return None

    def setData(self, index: QModelIndex, value, role: int = Qt.EditRole) -> bool:
        if self._locked or not index.isValid():
            return False
        cue = self.cue_at(index.row())
        if cue is None:
            return False
        col = index.column()
        if col == COL_ARMED and role == Qt.CheckStateRole:
            new_val = (value == Qt.Checked) or (value == Qt.Checked.value)
            if cue.armed != new_val:
                self.cue_edited.emit(cue.id, "armed", cue.armed, new_val)
            return True
        if role == Qt.EditRole:
            text = str(value).strip()
            if col in (COL_PRE_WAIT, COL_DURATION, COL_POST_WAIT):
                parsed = _parse_time_to_ms(text)
                if parsed is None:
                    return False
                field_name = {
                    COL_PRE_WAIT: "pre_wait_ms",
                    COL_DURATION: "duration_ms",
                    COL_POST_WAIT: "post_wait_ms",
                }[col]
                old_val = int(getattr(cue, field_name))
                if old_val != parsed:
                    self.cue_edited.emit(cue.id, field_name, old_val, parsed)
                return True
            if col == COL_FOLLOW:
                norm = text.lower().replace(" ", "_")
                valid = [m.value for m in FollowMode]
                if norm not in valid:
                    return False
                if cue.follow_mode != norm:
                    self.cue_edited.emit(cue.id, "follow_mode", cue.follow_mode, norm)
                return True
            field_map = {
                COL_NUMBER: "number",
                COL_NAME: "name",
                COL_NOTES: "notes",
                COL_HOTKEY: "hotkey",
            }
            field_name = field_map.get(col)
            if field_name:
                old_val = getattr(cue, field_name)
                new_val = (text or None) if field_name == "hotkey" else text
                if old_val != new_val:
                    self.cue_edited.emit(cue.id, field_name, old_val, new_val)
                return True
        return False


class CueRowDelegate(QStyledItemDelegate):
    """Paints cue color indicator bars, standby playhead markers, and live status progress."""

    def __init__(self, engine: CueEngine, parent=None) -> None:
        super().__init__(parent)
        self._engine = engine

    def createEditor(self, parent, option, index: QModelIndex):
        if index.column() == COL_FOLLOW:
            cb = QComboBox(parent)
            for m in FollowMode:
                cb.addItem(m.value)
            return cb
        if index.column() == COL_HOTKEY:
            return HotkeyEdit(parent)
        return super().createEditor(parent, option, index)

    def setEditorData(self, editor, index: QModelIndex) -> None:
        if index.column() == COL_FOLLOW and isinstance(editor, QComboBox):
            val = str(index.data(Qt.EditRole) or FollowMode.MANUAL.value)
            editor.setCurrentText(val)
            return
        if index.column() == COL_HOTKEY and isinstance(editor, HotkeyEdit):
            editor.setText(str(index.data(Qt.EditRole) or ""))
            return
        super().setEditorData(editor, index)

    def setModelData(self, editor, model, index: QModelIndex) -> None:
        if index.column() == COL_FOLLOW and isinstance(editor, QComboBox):
            model.setData(index, editor.currentText(), Qt.EditRole)
            return
        if index.column() == COL_HOTKEY and isinstance(editor, HotkeyEdit):
            model.setData(index, editor.text().strip(), Qt.EditRole)
            return
        super().setModelData(editor, model, index)

    def editorEvent(self, event, model, option, index: QModelIndex) -> bool:
        if index.column() == COL_ARMED and not (index.flags() & Qt.ItemIsEditable):
            from PySide6.QtCore import QEvent

            if event.type() == QEvent.MouseButtonRelease and event.button() == Qt.LeftButton:
                cur = index.data(Qt.CheckStateRole)
                nxt = Qt.Unchecked if cur == Qt.Checked else Qt.Checked
                return model.setData(index, nxt.value, Qt.CheckStateRole)
            if event.type() in (QEvent.MouseButtonPress, QEvent.MouseButtonDblClick):
                return True
        return super().editorEvent(event, model, option, index)

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex) -> None:
        cue: BaseCue | None = index.data(Qt.UserRole)
        col = index.column()
        rt = self._engine.get_runtime(cue.id) if cue is not None else None

        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        is_selected = bool(opt.state & QStyle.State_Selected)

        # Uniform full-row background fill across ALL columns (supports per-cue row_color)
        row_hex = str(getattr(cue, "row_color", None) or "").strip() if cue is not None else ""
        base_qc = QColor(row_hex) if row_hex else None
        has_row_col = base_qc is not None and base_qc.isValid()

        if is_selected:
            fill = QColor("#1E466E")
            if rt is not None and rt.state == CueState.RUNNING:
                fill = QColor("#1D5C34")
            elif rt is not None and rt.state == CueState.PAUSED:
                fill = QColor("#57400A")
            elif has_row_col:
                a = 0.48
                fill = QColor(
                    int(round(fill.red() * (1 - a) + base_qc.red() * a)),
                    int(round(fill.green() * (1 - a) + base_qc.green() * a)),
                    int(round(fill.blue() * (1 - a) + base_qc.blue() * a)),
                )
            painter.fillRect(opt.rect, fill)
            opt.backgroundBrush = QBrush(fill) if hasattr(opt, "backgroundBrush") else opt.backgroundBrush
            opt.state &= ~QStyle.State_Selected
            opt.state &= ~QStyle.State_HasFocus
        elif has_row_col:
            bg = QColor("#0d110e")
            a = 0.34
            fill = QColor(
                int(round(bg.red() * (1 - a) + base_qc.red() * a)),
                int(round(bg.green() * (1 - a) + base_qc.green() * a)),
                int(round(bg.blue() * (1 - a) + base_qc.blue() * a)),
            )
            painter.fillRect(opt.rect, fill)
            opt.backgroundBrush = QBrush(fill) if hasattr(opt, "backgroundBrush") else opt.backgroundBrush

        super().paint(painter, opt, index)
        if cue is None or rt is None:
            return

        # Distinct selected outline across all columns (drawn inside rect to avoid bleeding)
        if is_selected:
            painter.save()
            painter.setPen(QPen(QColor("#4DA3FF"), 1))
            painter.drawLine(opt.rect.left(), opt.rect.top(), opt.rect.right(), opt.rect.top())
            painter.drawLine(opt.rect.left(), opt.rect.bottom(), opt.rect.right(), opt.rect.bottom())
            painter.restore()

        if col == COL_NAME and isinstance(cue, GroupCue):
            from PySide6.QtCore import QPointF
            from PySide6.QtGui import QPolygonF
            painter.save()
            painter.setRenderHint(QPainter.Antialiasing, True)
            painter.setBrush(QBrush(QColor("#C7D4EA")))
            painter.setPen(Qt.NoPen)
            cx = float(opt.rect.left() + 13)
            cy = float(opt.rect.center().y())
            if cue.expanded:
                tri = QPolygonF([QPointF(cx - 5.5, cy - 3.5), QPointF(cx + 5.5, cy - 3.5), QPointF(cx, cy + 4.5)])
            else:
                tri = QPolygonF([QPointF(cx - 3.5, cy - 5.5), QPointF(cx + 4.5, cy), QPointF(cx - 3.5, cy + 5.5)])
            painter.drawPolygon(tri)
            painter.restore()

        elif col == COL_ARMED:
            bar_color = "#50C878" if rt.state == CueState.RUNNING else (cue.color or "#3A3A3C")
            bar_rect = QRect(opt.rect.left(), opt.rect.top() + 1, 4, opt.rect.height() - 2)
            painter.fillRect(bar_rect, QColor(bar_color))
            if self._engine.show.parent_group_of(cue.id) is not None:
                indent_rect = QRect(opt.rect.left() + 5, opt.rect.top(), 2, opt.rect.height())
                painter.fillRect(indent_rect, QColor("#3B5B6E"))
            if cue.id == self._engine.standby_cue_id:
                painter.save()
                painter.setPen(QPen(QColor("#4DA3FF"), 2))
                x = opt.rect.right() - 7
                cy = opt.rect.center().y()
                painter.drawLine(x, cy - 3, x + 4, cy)
                painter.drawLine(x + 4, cy, x, cy + 3)
                painter.restore()

        elif col == COL_STATUS:
            eff_dur = effective_cue_duration_ms(cue)
            if rt.state in (CueState.RUNNING, CueState.PAUSED) and eff_dur > 0:
                now = time.monotonic_ns()
                pct = min(1.0, rt.elapsed_ms(now) / max(1, eff_dur))
                bar_w = int((opt.rect.width() - 8) * pct)
                bar_rect = QRect(opt.rect.left() + 4, opt.rect.bottom() - 5, bar_w, 3)
                color = "#E5A00D" if rt.state == CueState.PAUSED else "#50C878"
                painter.fillRect(bar_rect, QColor(color))


class CueTableView(QTableView):
    """Cue list view with external file drag-and-drop, grouping menu, row reorder, and focus safety."""

    editor_active_changed = Signal(bool)
    move_cue_requested = Signal(int, int)
    files_dropped = Signal(list, int)  # list[str], target_row
    drop_into_group_requested = Signal(int, str)  # from_row, group_cue_id
    group_selected_requested = Signal(str)  # mode ("timeline" | "playlist")
    ungroup_selected_requested = Signal()
    remove_from_group_requested = Signal()
    toggle_group_expanded_requested = Signal(str)  # group_cue_id
    add_to_cards_requested = Signal()
    retarget_cue_requested = Signal(str, str)  # interactive_cue_id, target_cue_id

    INTERNAL_ROW_MIME = "application/x-showcue-row"

    def __init__(self, engine: CueEngine, parent=None) -> None:
        super().__init__(parent)
        self._engine = engine
        self._locked = False
        self._drop_indicator_row: int | None = None
        self._drop_into_group_id: str | None = None
        self._retarget_cue_id: str | None = None
        self._dragging_row: int | None = None
        self._restoring_col_widths = False
        self.setAlternatingRowColors(True)
        self.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.setContextMenuPolicy(Qt.CustomContextMenu)
        self.customContextMenuRequested.connect(self._open_context_menu)
        self.verticalHeader().setVisible(False)
        self.verticalHeader().setDefaultSectionSize(28)
        self.horizontalHeader().setStretchLastSection(True)
        self.horizontalHeader().setMinimumSectionSize(24)
        self.horizontalHeader().setSectionResizeMode(QHeaderView.Interactive)
        self.horizontalHeader().sectionResized.connect(self._save_column_widths)
        self.setEditTriggers(QAbstractItemView.DoubleClicked | QAbstractItemView.EditKeyPressed)
        self.setItemDelegate(CueRowDelegate(engine, self))
        self.setColumnWidth(COL_ARMED, 32)
        self.setColumnWidth(COL_NUMBER, 64)

        self.setAcceptDrops(True)
        self.viewport().setAcceptDrops(True)
        self.setDragEnabled(True)
        self.setDropIndicatorShown(True)
        self.setDefaultDropAction(Qt.MoveAction)
        self.setDragDropOverwriteMode(False)
        self.setDragDropMode(QAbstractItemView.DragDrop)

    def setModel(self, model) -> None:
        super().setModel(model)
        self._restoring_col_widths = True
        try:
            self.setColumnWidth(COL_ARMED, 32)
            self.setColumnWidth(COL_NUMBER, 64)
            self._restore_column_widths()
        finally:
            self._restoring_col_widths = False

    def _save_column_widths(self, *_a) -> None:
        if self._restoring_col_widths or self.model() is None:
            return
        widths = [self.columnWidth(i) for i in range(self.model().columnCount())]
        QSettings("QCue", "ShowCue").setValue("cue_table_column_widths", widths)

    def _restore_column_widths(self) -> None:
        if self.model() is None:
            return
        raw = QSettings("QCue", "ShowCue").value("cue_table_column_widths")
        if not raw or not isinstance(raw, (list, tuple)):
            return
        for i, val in enumerate(raw):
            if i >= self.model().columnCount():
                break
            try:
                w = int(val)
            except (TypeError, ValueError):
                continue
            if w >= 24:
                self.setColumnWidth(i, w)

    def selectionChanged(self, selected, deselected) -> None:
        super().selectionChanged(selected, deselected)
        self.viewport().update()

    def focusInEvent(self, event) -> None:
        super().focusInEvent(event)
        self.viewport().update()

    def focusOutEvent(self, event) -> None:
        super().focusOutEvent(event)
        self.viewport().update()

    def set_locked(self, locked: bool) -> None:
        self._locked = bool(locked)
        self.setAcceptDrops(not self._locked)
        self.viewport().setAcceptDrops(not self._locked)
        self.setDragEnabled(not self._locked)

    def startDrag(self, supported_actions) -> None:
        if self._locked:
            return
        idx = self.currentIndex()
        if not idx.isValid():
            selected = self.selectionModel().selectedRows() if self.selectionModel() else []
            if not selected:
                return
            idx = selected[0]
        mime = QMimeData()
        self._dragging_row = idx.row()
        mime.setData(self.INTERNAL_ROW_MIME, str(idx.row()).encode("utf-8"))
        drag = QDrag(self)
        drag.setMimeData(mime)

        # Render a floating ghost pill of the cue being dragged
        cue = self.model().cue_at(idx.row()) if hasattr(self.model(), "cue_at") else None
        if cue is not None:
            from PySide6.QtGui import QFont, QPixmap

            num = f"Q{cue.number}  " if cue.number else ""
            label = f"⋮⋮  {num}{cue.name or cue.type}"
            pm = QPixmap(min(360, max(160, len(label) * 8 + 28)), 30)
            pm.fill(Qt.transparent)
            p = QPainter(pm)
            p.setRenderHint(QPainter.Antialiasing)
            p.setPen(QPen(QColor("#4DA3FF"), 2))
            p.setBrush(QColor(30, 44, 68, 235))
            p.drawRoundedRect(1, 1, pm.width() - 2, pm.height() - 2, 6, 6)
            f = QFont(self.font())
            f.setBold(True)
            p.setFont(f)
            p.setPen(QColor("#EAF2FF"))
            p.drawText(pm.rect().adjusted(10, 0, -10, 0), Qt.AlignVCenter | Qt.AlignLeft, label)
            p.end()
            drag.setPixmap(pm)
            drag.setHotSpot(pm.rect().center())

        self.viewport().update()
        drag.exec(Qt.MoveAction)
        self._dragging_row = None
        self.viewport().update()

    def dragEnterEvent(self, event) -> None:
        if self._locked:
            event.ignore()
            return
        mime = event.mimeData()
        if mime.hasFormat(self.INTERNAL_ROW_MIME) or self._extract_supported_urls(mime):
            event.acceptProposedAction()
            return
        event.ignore()

    def dragMoveEvent(self, event) -> None:
        if self._locked:
            event.ignore()
            return
        mime = event.mimeData()
        if mime.hasFormat(self.INTERNAL_ROW_MIME) or self._extract_supported_urls(mime):
            self._update_drop_preview(event.position().toPoint(), is_internal=mime.hasFormat(self.INTERNAL_ROW_MIME))
            event.acceptProposedAction()
            return
        self._clear_drop_preview()
        event.ignore()

    def dragLeaveEvent(self, event) -> None:
        self._clear_drop_preview()
        super().dragLeaveEvent(event)

    def _clear_drop_preview(self) -> None:
        if self._drop_indicator_row is not None or self._drop_into_group_id is not None or self._retarget_cue_id is not None:
            self._drop_indicator_row = None
            self._drop_into_group_id = None
            self._retarget_cue_id = None
            self.viewport().update()

    def _update_drop_preview(self, pos, is_internal: bool = True) -> None:
        idx = self.indexAt(pos)
        self._drop_into_group_id = None
        self._retarget_cue_id = None
        if idx.isValid():
            cue = idx.data(Qt.UserRole)
            rect = self.visualRect(idx)
            rel_y = (pos.y() - rect.top()) / max(1, rect.height())
            if is_internal and self._dragging_row is not None and 0 <= self._dragging_row < self.model().rowCount():
                dragged = self.model().cue_at(self._dragging_row)
                if (
                    dragged is not None
                    and cue is not None
                    and dragged.id != cue.id
                    and dragged.type in ("fade", "start", "stop", "load", "goto", "devamp")
                    and 0.2 <= rel_y <= 0.8
                ):
                    self._retarget_cue_id = cue.id
                    self._drop_indicator_row = idx.row()
                    self.viewport().update()
                    return
            if is_internal and isinstance(cue, GroupCue):
                # Middle 60% of a Group row drops inside the group; edges reorder before/after
                if 0.2 <= rel_y <= 0.8:
                    self._drop_into_group_id = cue.id
                    self._drop_indicator_row = idx.row()
                    self.viewport().update()
                    return
            self._drop_indicator_row = idx.row() + (1 if pos.y() > rect.center().y() else 0)
        else:
            self._drop_indicator_row = self.model().rowCount()
        self.viewport().update()

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        if (
            self._dragging_row is None
            and self._drop_indicator_row is None
            and self._drop_into_group_id is None
            and self._retarget_cue_id is None
        ):
            return
        painter = QPainter(self.viewport())
        painter.setRenderHint(QPainter.Antialiasing)
        vw = self.viewport().width()
        # Dim and outline the source row being dragged
        if self._dragging_row is not None and 0 <= self._dragging_row < self.model().rowCount():
            src_rect = self.visualRect(self.model().index(self._dragging_row, 0))
            if src_rect.isValid():
                full_src = QRect(2, src_rect.top() + 1, vw - 4, src_rect.height() - 2)
                painter.setPen(QPen(QColor("#4DA3FF"), 1, Qt.DashLine))
                painter.setBrush(QColor(15, 22, 34, 130))
                painter.drawRoundedRect(full_src, 3, 3)
        if self._retarget_cue_id is not None and self._drop_indicator_row is not None:
            rect = self.visualRect(self.model().index(self._drop_indicator_row, 0))
            full_rect = QRect(2, rect.top() + 1, vw - 4, rect.height() - 2)
            painter.setPen(QPen(QColor("#50C878"), 2))
            painter.setBrush(QColor(80, 200, 120, 40))
            painter.drawRoundedRect(full_rect, 4, 4)
            painter.drawText(full_rect.adjusted(0, 0, -10, 0), Qt.AlignRight | Qt.AlignVCenter, "↳ Target this Cue")
        elif self._drop_into_group_id is not None and self._drop_indicator_row is not None:
            rect = self.visualRect(self.model().index(self._drop_indicator_row, 0))
            full_rect = QRect(2, rect.top() + 1, vw - 4, rect.height() - 2)
            painter.setPen(QPen(QColor("#FFD166"), 2))
            painter.setBrush(QColor(255, 209, 102, 35))
            painter.drawRoundedRect(full_rect, 4, 4)
            painter.drawText(full_rect.adjusted(0, 0, -10, 0), Qt.AlignRight | Qt.AlignVCenter, "↳ Drop inside Group")
        elif self._drop_indicator_row is not None:
            rc = self.model().rowCount()
            if rc == 0:
                y = 2
            elif self._drop_indicator_row >= rc:
                last_rect = self.visualRect(self.model().index(rc - 1, 0))
                y = last_rect.bottom()
            else:
                y = self.visualRect(self.model().index(self._drop_indicator_row, 0)).top()
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(77, 163, 255, 55))
            painter.drawRect(0, y - 5, vw, 10)
            painter.setPen(QPen(QColor("#4DA3FF"), 4))
            painter.drawLine(6, y, vw - 6, y)
            painter.setBrush(QColor("#4DA3FF"))
            painter.drawEllipse(QRect(1, y - 5, 10, 10))
            painter.drawEllipse(QRect(vw - 11, y - 5, 10, 10))
            badge_rect = QRect(vw - 92, max(2, y - 11), 78, 20)
            painter.setPen(QPen(QColor("#4DA3FF"), 1))
            painter.setBrush(QColor(22, 38, 62, 235))
            painter.drawRoundedRect(badge_rect, 4, 4)
            painter.setPen(QColor("#EAF2FF"))
            painter.drawText(badge_rect, Qt.AlignCenter, "Move here")
        painter.end()

    def dropEvent(self, event) -> None:
        if self._locked:
            self._clear_drop_preview()
            event.ignore()
            return
        mime = event.mimeData()
        pos = event.position().toPoint()
        self._update_drop_preview(pos, is_internal=mime.hasFormat(self.INTERNAL_ROW_MIME))
        into_group = self._drop_into_group_id
        retarget_id = self._retarget_cue_id
        target_row = self._drop_indicator_row if self._drop_indicator_row is not None else self.model().rowCount()
        self._clear_drop_preview()

        if mime.hasFormat(self.INTERNAL_ROW_MIME):
            try:
                from_row = int(bytes(mime.data(self.INTERNAL_ROW_MIME)).decode("utf-8"))
            except ValueError:
                event.ignore()
                return
            if retarget_id is not None and 0 <= from_row < self.model().rowCount():
                src_cue = self.model().cue_at(from_row)
                if src_cue is not None:
                    self.retarget_cue_requested.emit(src_cue.id, retarget_id)
                event.acceptProposedAction()
                return
            if into_group is not None and 0 <= from_row < self.model().rowCount():
                self.drop_into_group_requested.emit(from_row, into_group)
                event.acceptProposedAction()
                return
            if 0 <= from_row < self.model().rowCount() and from_row != target_row:
                self.move_cue_requested.emit(from_row, target_row)
            event.acceptProposedAction()
            return

        paths = self._extract_supported_urls(mime)
        if paths:
            self.files_dropped.emit(paths, target_row)
            event.acceptProposedAction()
            return
        event.ignore()

    def _extract_supported_urls(self, mime: QMimeData) -> list[str]:
        if not mime.hasUrls():
            return []
        accepted: list[str] = []
        for url in mime.urls():
            if url.isLocalFile():
                local = url.toLocalFile()
                if classify_media_extension(local) is not None:
                    accepted.append(local)
        return accepted

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.LeftButton:
            idx = self.indexAt(event.position().toPoint())
            if idx.isValid():
                if idx.column() == COL_ARMED:
                    cur = idx.data(Qt.CheckStateRole)
                    nxt = Qt.Unchecked if cur == Qt.Checked else Qt.Checked
                    self.model().setData(idx, nxt.value, Qt.CheckStateRole)
                    event.accept()
                    return
                if idx.column() == COL_NAME:
                    cue = idx.data(Qt.UserRole)
                    if isinstance(cue, GroupCue):
                        cell_rect = self.visualRect(idx)
                        if event.position().x() <= cell_rect.left() + 28:
                            self.toggle_group_expanded_requested.emit(cue.id)
                            event.accept()
                            return
        super().mousePressEvent(event)

    def _open_context_menu(self, pos) -> None:
        if self._locked:
            return
        menu = QMenu(self)
        act_tl = menu.addAction("Group Selected → Timeline (Start All)")
        act_pl = menu.addAction("Group Selected → Playlist (Sequential)")
        act_tl.triggered.connect(lambda: self.group_selected_requested.emit(GroupMode.TIMELINE.value))
        act_pl.triggered.connect(lambda: self.group_selected_requested.emit(GroupMode.PLAYLIST.value))
        menu.addSeparator()

        idx = self.indexAt(pos)
        cue = idx.data(Qt.UserRole) if idx.isValid() else None
        if isinstance(cue, GroupCue):
            exp_lbl = "Collapse Group" if cue.expanded else "Expand Group"
            act_exp = menu.addAction(exp_lbl)
            act_exp.triggered.connect(lambda: self.toggle_group_expanded_requested.emit(cue.id))
            act_ug = menu.addAction("Ungroup Children")
            act_ug.triggered.connect(self.ungroup_selected_requested.emit)
        elif isinstance(cue, BaseCue) and self._engine.show.parent_group_of(cue.id) is not None:
            act_rem = menu.addAction("Remove from Group")
            act_rem.triggered.connect(self.remove_from_group_requested.emit)
        if cue is not None or self.selectionModel().hasSelection():
            menu.addSeparator()
            selected_rows = self.selectionModel().selectedRows()
            card_lbl = "Add Selected to Card(s)" if len(selected_rows) > 1 else "Add to Card"
            act_card = menu.addAction(card_lbl)
            act_card.triggered.connect(self.add_to_cards_requested.emit)
        menu.exec(self.viewport().mapToGlobal(pos))

    def edit(self, index: QModelIndex, trigger: QAbstractItemView.EditTrigger, event) -> bool:
        started = super().edit(index, trigger, event)
        if started:
            self.editor_active_changed.emit(True)
        return started

    def closeEditor(self, editor, hint) -> None:
        super().closeEditor(editor, hint)
        self.editor_active_changed.emit(False)
        self.setFocus(Qt.OtherFocusReason)
