"""Dedicated Inspector tab for Special LX latching overlay cues."""

from __future__ import annotations

from typing import Callable

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QBrush, QColor
from PySide6.QtWidgets import (
    QAbstractItemView,
    QColorDialog,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMenu,
    QMessageBox,
    QPushButton,
    QStyledItemDelegate,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from core.show_model import Show, SpecialLXCue
from ui.cue_table import HotkeyEdit


class _SpecialHotkeyDelegate(QStyledItemDelegate):
    """Inline HotkeyEdit delegate for the Specials table Hotkey column."""

    def createEditor(self, parent, option, index):  # noqa: N802
        return HotkeyEdit(parent)

    def setEditorData(self, editor, index) -> None:  # noqa: N802
        if isinstance(editor, HotkeyEdit):
            editor.setText(str(index.data(Qt.EditRole) or ""))
            return
        super().setEditorData(editor, index)

    def setModelData(self, editor, model, index) -> None:  # noqa: N802
        if isinstance(editor, HotkeyEdit):
            model.setData(index, editor.text().strip(), Qt.EditRole)
            return
        super().setModelData(editor, model, index)


class _SpecialHotkeyDialog(QDialog):
    """Small dialog to assign or clear a hotkey for a Special LX cue."""

    def __init__(self, name: str, current_hotkey: str = "", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"Set Hotkey — {name}")
        self.setMinimumWidth(280)
        layout = QVBoxLayout(self)
        form = QFormLayout()
        self.hk_edit = HotkeyEdit()
        self.hk_edit.setText(current_hotkey or "")
        self.hk_edit.setPlaceholderText("Press key or combo (e.g. F5, Ctrl+H)")
        form.addRow("Hotkey:", self.hk_edit)
        layout.addLayout(form)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        clear_btn = buttons.addButton("Clear", QDialogButtonBox.DestructiveRole)
        clear_btn.clicked.connect(self._clear_and_accept)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self._cleared = False

    def _clear_and_accept(self) -> None:
        self._cleared = True
        self.accept()

    def result_hotkey(self) -> str | None:
        if self._cleared:
            return None
        val = self.hk_edit.text().strip()
        return val or None


class SpecialsInspectorWidget(QWidget):
    """Inspector tab managing Special LX overlay cues (Name + Duration + Toggle)."""

    modified = Signal()
    toggle_requested = Signal(str)  # special_id
    add_to_cards_requested = Signal(list)  # list[SpecialLXCue]
    remove_requested = Signal(str)  # special_id

    def __init__(
        self,
        is_special_active: Callable[[str], bool] | None = None,
        validate_hotkey: Callable[[str], str | None] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._show: Show | None = None
        self._is_special_active = is_special_active
        self._validate_hotkey = validate_hotkey
        self._locked: bool = False
        self._populating: bool = False

        root = QHBoxLayout(self)
        root.setContentsMargins(12, 8, 12, 8)
        root.setSpacing(0)

        self._card = QFrame()
        self._card.setObjectName("specialsCard")
        self._card.setStyleSheet(
            "QFrame#specialsCard { background-color: #181c20; border: 1px solid #303840; border-radius: 8px; }"
        )
        card_layout = QVBoxLayout(self._card)
        card_layout.setContentsMargins(10, 10, 10, 10)
        card_layout.setSpacing(6)

        header_row = QHBoxLayout()
        title_lbl = QLabel("Special LX")
        title_lbl.setStyleSheet("font-weight: 700; font-size: 13px; color: #e8eaed; border: none;")
        header_row.addWidget(title_lbl, 1)

        self.toggle_btn = QPushButton("Toggle ON / OFF")
        self.toggle_btn.setToolTip("Toggle the selected Special LX cue(s)")
        self.toggle_btn.clicked.connect(self._toggle_selected)
        header_row.addWidget(self.toggle_btn)

        self.remove_btn = QPushButton("Remove")
        self.remove_btn.setToolTip("Delete the selected Special LX cue(s)")
        self.remove_btn.clicked.connect(self._remove_selected)
        header_row.addWidget(self.remove_btn)
        card_layout.addLayout(header_row)

        hint = QLabel(
            "Right-click fixtures or groups in Lighting to create or update a Special LX. "
            "Persists across cues and ignores Stop, Panic, and Blackout."
        )
        hint.setStyleSheet("color: #9aa0a6; font-size: 11px; border: none;")
        hint.setWordWrap(True)
        card_layout.addWidget(hint)

        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(["Name", "Duration (ms)", "Hotkey", "State"])
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.table.setEditTriggers(
            QAbstractItemView.DoubleClicked | QAbstractItemView.EditKeyPressed
        )
        self.table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._on_context_menu)
        self.table.itemChanged.connect(self._on_item_changed)
        self.table.setItemDelegateForColumn(2, _SpecialHotkeyDelegate(self.table))

        hdr = self.table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.Stretch)
        hdr.setSectionResizeMode(1, QHeaderView.Fixed)
        self.table.setColumnWidth(1, 108)
        hdr.setSectionResizeMode(2, QHeaderView.Fixed)
        self.table.setColumnWidth(2, 84)
        hdr.setSectionResizeMode(3, QHeaderView.Fixed)
        self.table.setColumnWidth(3, 68)

        card_layout.addWidget(self.table, 1)

        root.addStretch(1)
        root.addWidget(self._card)
        root.addStretch(1)
        self._update_card_width()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._update_card_width()

    def _update_card_width(self) -> None:
        avail = max(0, self.width() - 24)
        target = max(400, int(round(self.width() / 3)))
        if avail > 0:
            self._card.setFixedWidth(min(target, avail))
        else:
            self._card.setFixedWidth(420)

    def bind_show(self, show: Show) -> None:
        self._show = show
        self.refresh()

    def set_locked(self, locked: bool) -> None:
        self._locked = bool(locked)
        self.remove_btn.setEnabled(not self._locked)
        self.table.setEditTriggers(
            QAbstractItemView.NoEditTriggers
            if self._locked
            else (QAbstractItemView.DoubleClicked | QAbstractItemView.EditKeyPressed)
        )

    def _is_active(self, special_id: str) -> bool:
        if self._is_special_active is None:
            return False
        try:
            return bool(self._is_special_active(special_id))
        except Exception:
            return False

    def refresh(self) -> None:
        """Rebuild the Specials table from show.special_lx_cues."""
        selected_ids = set(self._selected_special_ids())
        self._populating = True
        self.table.blockSignals(True)
        try:
            specials = list(self._show.special_lx_cues) if self._show is not None else []
            self.table.setRowCount(len(specials))
            for row, sp in enumerate(specials):
                active = self._is_active(sp.id)
                self._populate_row(row, sp, active)
                if sp.id in selected_ids:
                    self.table.selectRow(row)
        finally:
            self.table.blockSignals(False)
            self._populating = False

    def refresh_states(self) -> None:
        """Fast refresh of active/inactive visual indicators without disrupting edits."""
        if self._show is None or self._populating:
            return
        if self.table.rowCount() != len(self._show.special_lx_cues):
            self.refresh()
            return
        self._populating = True
        self.table.blockSignals(True)
        try:
            for row, sp in enumerate(self._show.special_lx_cues):
                active = self._is_active(sp.id)
                self._apply_row_state(row, sp, active)
        finally:
            self.table.blockSignals(False)
            self._populating = False

    def _populate_row(self, row: int, sp: SpecialLXCue, active: bool) -> None:
        name_item = QTableWidgetItem(sp.name)
        name_item.setData(Qt.UserRole, sp.id)
        self.table.setItem(row, 0, name_item)

        dur_item = QTableWidgetItem(str(max(0, int(sp.duration_ms))))
        dur_item.setData(Qt.UserRole, sp.id)
        dur_item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.table.setItem(row, 1, dur_item)

        hk_item = QTableWidgetItem(sp.hotkey or "")
        hk_item.setData(Qt.UserRole, sp.id)
        hk_item.setTextAlignment(Qt.AlignCenter)
        self.table.setItem(row, 2, hk_item)

        state_item = QTableWidgetItem()
        state_item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
        state_item.setData(Qt.UserRole, sp.id)
        self.table.setItem(row, 3, state_item)

        btn = QPushButton("● ON" if active else "OFF")
        btn.setCursor(Qt.PointingHandCursor)
        btn.setFixedHeight(22)
        btn.clicked.connect(lambda _c=False, sid=sp.id: self.toggle_requested.emit(sid))
        self.table.setCellWidget(row, 3, btn)

        self._apply_row_state(row, sp, active)

    def _apply_row_state(self, row: int, sp: SpecialLXCue, active: bool) -> None:
        btn = self.table.cellWidget(row, 3)
        if isinstance(btn, QPushButton):
            if active:
                btn.setText("● ON")
                btn.setStyleSheet(
                    "QPushButton { background: #1f6f3b; color: #ffffff; border: 1px solid #3fb950; "
                    "border-radius: 4px; font-weight: 700; font-size: 11px; padding: 1px 6px; }"
                    "QPushButton:hover { background: #268748; }"
                )
            else:
                btn.setText("OFF")
                btn.setStyleSheet(
                    "QPushButton { background: #24292f; color: #9aa0a6; border: 1px solid #3a424c; "
                    "border-radius: 4px; font-weight: 600; font-size: 11px; padding: 1px 6px; }"
                    "QPushButton:hover { background: #2f363f; color: #e6edf3; }"
                )

        ch_count = len(sp.fixture_states)
        hk_part = f" | Hotkey: {sp.hotkey}" if sp.hotkey else ""
        tip = (
            f"{sp.name} — {ch_count} fixture(s), fade {int(sp.duration_ms)} ms{hk_part}\n"
            f"OSC: /special/{sp.name} (or /special/{row + 1})"
        )
        bg = QBrush(QColor(30, 86, 49, 110)) if active else QBrush()
        if not active and sp.row_color:
            qc = QColor(sp.row_color)
            if qc.isValid():
                qc.setAlpha(45)
                bg = QBrush(qc)
        for col in (0, 1, 2, 3):
            it = self.table.item(row, col)
            if it is not None:
                it.setBackground(bg)
                it.setToolTip(tip)
        hk_it = self.table.item(row, 2)
        if hk_it is not None and hk_it.text() != (sp.hotkey or ""):
            hk_it.setText(sp.hotkey or "")

    def _selected_special_ids(self) -> list[str]:
        seen: set[str] = set()
        out: list[str] = []
        for idx in self.table.selectionModel().selectedRows():
            it = self.table.item(idx.row(), 0)
            if it is not None:
                sid = str(it.data(Qt.UserRole) or "")
                if sid and sid not in seen:
                    seen.add(sid)
                    out.append(sid)
        return out

    def _selected_specials(self) -> list[SpecialLXCue]:
        if self._show is None:
            return []
        out: list[SpecialLXCue] = []
        for sid in self._selected_special_ids():
            sp = self._show.get_special_lx(sid)
            if sp is not None:
                out.append(sp)
        return out

    def _toggle_selected(self) -> None:
        for sid in self._selected_special_ids():
            self.toggle_requested.emit(sid)

    def _remove_selected(self) -> None:
        if self._locked or self._show is None:
            return
        specials = self._selected_specials()
        if not specials:
            return
        label = specials[0].name if len(specials) == 1 else f"{len(specials)} Special LX cues"
        reply = QMessageBox.question(
            self,
            "Remove Special LX",
            f"Remove {label}?",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return
        for sp in specials:
            self.remove_requested.emit(sp.id)

    def _on_item_changed(self, item: QTableWidgetItem) -> None:
        if self._populating or self._show is None or self._locked:
            return
        sid = str(item.data(Qt.UserRole) or "")
        sp = self._show.get_special_lx(sid)
        if sp is None:
            return
        col = item.column()
        if col == 0:
            new_name = item.text().strip()
            if not new_name:
                self._populating = True
                self.table.blockSignals(True)
                item.setText(sp.name)
                self.table.blockSignals(False)
                self._populating = False
                return
            sp.name = new_name
            self.modified.emit()
            self.refresh_states()
        elif col == 1:
            raw = item.text().strip().lower().replace("ms", "").strip()
            try:
                val = max(0, int(float(raw)))
            except ValueError:
                self._populating = True
                self.table.blockSignals(True)
                item.setText(str(max(0, int(sp.duration_ms))))
                self.table.blockSignals(False)
                self._populating = False
                return
            sp.duration_ms = val
            self._populating = True
            self.table.blockSignals(True)
            item.setText(str(val))
            self.table.blockSignals(False)
            self._populating = False
            self.modified.emit()
            self.refresh_states()
        elif col == 2:
            new_hk = item.text().strip() or None
            if new_hk and self._validate_hotkey is not None:
                err = self._validate_hotkey(new_hk)
                if err:
                    QMessageBox.warning(self, "Invalid Hotkey", err)
                    self._populating = True
                    self.table.blockSignals(True)
                    item.setText(sp.hotkey or "")
                    self.table.blockSignals(False)
                    self._populating = False
                    return
            sp.hotkey = new_hk
            self.modified.emit()
            self.refresh_states()

    def _on_context_menu(self, pos) -> None:
        if self._show is None:
            return
        item = self.table.itemAt(pos)
        if item is not None and not item.isSelected():
            self.table.clearSelection()
            self.table.selectRow(item.row())
        specials = self._selected_specials()
        if not specials:
            return

        menu = QMenu(self.table)
        first = specials[0]
        is_on = self._is_active(first.id)
        toggle_label = "Toggle OFF" if (len(specials) == 1 and is_on) else (
            "Toggle ON" if len(specials) == 1 else "Toggle ON / OFF"
        )
        act_toggle = menu.addAction(toggle_label)
        act_cards = menu.addAction("Add to Cards")
        act_hotkey = None
        act_color = None
        if len(specials) == 1 and not self._locked:
            menu.addSeparator()
            hk_txt = f"Set Hotkey… ({first.hotkey})" if first.hotkey else "Set Hotkey…"
            act_hotkey = menu.addAction(hk_txt)
            act_color = menu.addAction("Set Color…")
        menu.addSeparator()
        act_remove = menu.addAction("Remove Special")
        act_remove.setEnabled(not self._locked)

        chosen = menu.exec(self.table.viewport().mapToGlobal(pos))
        if chosen is None:
            return
        if chosen is act_toggle:
            for sp in specials:
                self.toggle_requested.emit(sp.id)
        elif chosen is act_cards:
            self.add_to_cards_requested.emit(list(specials))
        elif chosen is act_hotkey and len(specials) == 1:
            dlg = _SpecialHotkeyDialog(first.name, first.hotkey or "", parent=self)
            if dlg.exec() == QDialog.Accepted:
                new_hk = dlg.result_hotkey()
                if new_hk and self._validate_hotkey is not None:
                    err = self._validate_hotkey(new_hk)
                    if err:
                        QMessageBox.warning(self, "Invalid Hotkey", err)
                        return
                first.hotkey = new_hk
                self.modified.emit()
                self.refresh_states()
        elif chosen is act_color and len(specials) == 1:
            initial = QColor(first.row_color) if first.row_color else QColor("#d49b2a")
            col = QColorDialog.getColor(initial, self, f"Color for {first.name}")
            if col.isValid():
                first.row_color = col.name()
                self.modified.emit()
                self.refresh_states()
        elif chosen is act_remove:
            self._remove_selected()
