"""Customizable grid of clickable cue trigger cards for the inspector."""

from __future__ import annotations

from typing import Callable

from PySide6.QtCore import QMimeData, QRect, Qt, Signal
from PySide6.QtGui import QColor, QDrag, QFontMetrics
from PySide6.QtWidgets import (
    QApplication,
    QColorDialog,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from core.show_model import BaseCue, Show, SpecialLXCue


class _CardButton(QPushButton):
    """Square card button supporting drag-and-drop swapping."""

    _MIME = "application/x-qcue-card"

    def __init__(self, inspector: CardsInspectorWidget, row: int, col: int) -> None:
        super().__init__()
        self._inspector = inspector
        self.row = row
        self.col = col
        self._drag_start_pos = None
        self.setAcceptDrops(True)

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton and self._inspector.edit_mode_btn.isChecked():
            self._drag_start_pos = event.position().toPoint()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if (
            self._inspector.edit_mode_btn.isChecked()
            and self._drag_start_pos is not None
            and (event.buttons() & Qt.LeftButton)
            and (event.position().toPoint() - self._drag_start_pos).manhattanLength()
            >= QApplication.startDragDistance()
        ):
            self._drag_start_pos = None
            drag = QDrag(self)
            mime = QMimeData()
            mime.setData(self._MIME, f"{self.row},{self.col}".encode("utf-8"))
            drag.setMimeData(mime)
            drag.setPixmap(self.grab())
            drag.setHotSpot(event.position().toPoint())
            self.setDown(False)
            drag.exec(Qt.MoveAction)
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        self._drag_start_pos = None
        super().mouseReleaseEvent(event)

    def dragEnterEvent(self, event) -> None:  # noqa: N802
        if self._inspector.edit_mode_btn.isChecked() and event.mimeData().hasFormat(self._MIME):
            event.acceptProposedAction()
            self.setStyleSheet(
                self.styleSheet()
                + " QPushButton { border: 2px solid #5b8cff; }"
            )
        else:
            event.ignore()

    def dragLeaveEvent(self, event) -> None:  # noqa: N802
        self._inspector._update_button_display(self, self.row, self.col)
        super().dragLeaveEvent(event)

    def dropEvent(self, event) -> None:  # noqa: N802
        if not self._inspector.edit_mode_btn.isChecked() or not event.mimeData().hasFormat(self._MIME):
            event.ignore()
            return
        raw = bytes(event.mimeData().data(self._MIME)).decode("utf-8", errors="ignore")
        try:
            src_r, src_c = (int(x) for x in raw.split(",", 1))
        except ValueError:
            event.ignore()
            return
        self._inspector._swap_slots(src_r, src_c, self.row, self.col)
        event.acceptProposedAction()


class _SquareGridContainer(QWidget):
    """Container widget that keeps card buttons strictly square (>= 32x32)."""

    def __init__(self, inspector: CardsInspectorWidget) -> None:
        super().__init__()
        self._inspector = inspector

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._inspector.update_card_square_sizes()


class _AutoFitLabel(QLabel):
    """Word-wrapping QLabel that shrinks its font to fit its box instead of growing it."""

    def __init__(self, max_pt: int = 13, min_pt: int = 7, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._max_pt = max_pt
        self._min_pt = min_pt
        self.setAlignment(Qt.AlignCenter)
        self.setWordWrap(True)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)

    def setText(self, text: str) -> None:  # noqa: N802
        super().setText(text)
        self._fit_font()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._fit_font()

    def _fit_font(self) -> None:
        text = self.text()
        w = self.width()
        h = self.height()
        if not text or w <= 4 or h <= 4:
            return
        font = self.font()
        bounds = QRect(0, 0, w, 10000)
        for pt in range(self._max_pt, self._min_pt - 1, -1):
            font.setPointSize(pt)
            fm = QFontMetrics(font)
            rect = fm.boundingRect(bounds, Qt.AlignCenter | Qt.TextWordWrap, text)
            if rect.width() <= w and rect.height() <= h:
                break
        self.setFont(font)


class _AssignCardDialog(QDialog):
    """Dialog to assign a cue number or Special LX and optional custom label to a card."""

    def __init__(
        self,
        cues: list[BaseCue],
        specials: list[SpecialLXCue] | None = None,
        current_number: str = "",
        current_special_id: str = "",
        current_label: str = "",
        current_color: str = "",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Assign Card to Cue / Special LX")
        self.setMinimumWidth(340)
        self._color = current_color.strip()
        self._user_picked_color = bool(self._color)
        self._cue_row_colors: dict[str, str] = {}
        self._special_colors: dict[str, str] = {}

        layout = QVBoxLayout(self)
        form = QFormLayout()

        self.cue_combo = QComboBox()
        self.cue_combo.setEditable(True)
        self.cue_combo.setToolTip("Select a cue or Special LX from the list, or type a cue number directly")
        if self.cue_combo.lineEdit() is not None:
            self.cue_combo.lineEdit().setPlaceholderText("Type cue # or pick cue / Special LX")
        self.cue_combo.addItem("", ("", ""))
        for sp in (specials or []):
            display = f"★ Special — {sp.name}"
            self.cue_combo.addItem(display, ("special", sp.id))
            sc = str(getattr(sp, "row_color", "") or "").strip()
            if sc:
                self._special_colors[sp.id] = sc
        for cue in cues:
            num = str(cue.number or "").strip()
            if not num:
                continue
            display = f"Q{num} — {cue.name}" if cue.name else f"Q{num}"
            self.cue_combo.addItem(display, ("cue", num))
            rc = str(getattr(cue, "row_color", "") or "").strip()
            if rc:
                self._cue_row_colors[num] = rc

        if current_special_id:
            idx = self.cue_combo.findData(("special", current_special_id))
            if idx >= 0:
                self.cue_combo.setCurrentIndex(idx)
            if not self._color and current_special_id in self._special_colors:
                self._color = self._special_colors[current_special_id]
        elif current_number:
            idx = self.cue_combo.findData(("cue", current_number))
            if idx >= 0:
                self.cue_combo.setCurrentIndex(idx)
            else:
                self.cue_combo.setEditText(current_number)
            if not self._color and current_number in self._cue_row_colors:
                self._color = self._cue_row_colors[current_number]

        self.cue_combo.currentIndexChanged.connect(self._on_cue_changed)

        cue_hint = QLabel("Select a cue or Special LX from the list, or type a cue number directly.")
        cue_hint.setStyleSheet("color: #9aa0a6; font-size: 11px;")

        self.label_edit = QLineEdit(current_label)
        self.label_edit.setPlaceholderText("Optional custom label")

        color_row = QHBoxLayout()
        self.color_btn = QPushButton()
        self.color_btn.setFixedHeight(26)
        self.color_btn.clicked.connect(self._pick_color)
        reset_color_btn = QPushButton("Reset Color")
        reset_color_btn.clicked.connect(self._reset_color)
        color_row.addWidget(self.color_btn, 1)
        color_row.addWidget(reset_color_btn)
        self._update_color_preview()

        form.addRow("Cue / Special:", self.cue_combo)
        form.addRow("", cue_hint)
        form.addRow("Label:", self.label_edit)
        form.addRow("Color:", color_row)
        layout.addLayout(form)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        clear_btn = buttons.addButton("Clear", QDialogButtonBox.DestructiveRole)
        clear_btn.clicked.connect(self._clear_and_accept)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        self._cleared = False

    def _on_cue_changed(self, _index: int) -> None:
        if self._user_picked_color:
            return
        data = self.cue_combo.currentData()
        if isinstance(data, tuple) and len(data) == 2:
            kind, val = data
            if kind == "special":
                self._color = self._special_colors.get(str(val), "")
            elif kind == "cue":
                self._color = self._cue_row_colors.get(str(val), "")
            else:
                self._color = ""
        else:
            num = str(self.cue_combo.currentText() or "").strip()
            self._color = self._cue_row_colors.get(num, "")
        self._update_color_preview()

    def _pick_color(self) -> None:
        initial = QColor(self._color) if self._color else QColor("#2c3545")
        chosen = QColorDialog.getColor(initial, self, "Choose Card Color")
        if chosen.isValid():
            self._color = chosen.name()
            self._user_picked_color = True
            self._update_color_preview()

    def _reset_color(self) -> None:
        self._color = ""
        self._user_picked_color = False
        self._update_color_preview()

    def _update_color_preview(self) -> None:
        if self._color:
            self.color_btn.setText("")
            self.color_btn.setStyleSheet(
                f"background-color: {self._color}; border: 1px solid #555; border-radius: 4px;"
            )
        else:
            self.color_btn.setText("Pick")
            self.color_btn.setStyleSheet("")

    def _clear_and_accept(self) -> None:
        self._cleared = True
        self.accept()

    def result_values(self) -> tuple[str, str, str, str]:
        if self._cleared:
            return "", "", "", ""
        idx = self.cue_combo.currentIndex()
        data = self.cue_combo.itemData(idx)
        text = self.cue_combo.currentText().strip()
        if isinstance(data, tuple) and len(data) == 2 and (text == self.cue_combo.itemText(idx) or not text):
            kind, val = data
            if kind == "special":
                return "", str(val).strip(), self.label_edit.text().strip(), self._color
            if kind == "cue":
                return str(val).strip(), "", self.label_edit.text().strip(), self._color
            return "", "", "", ""
        cue_number = text.lstrip("Qq").split("—", 1)[0].strip()
        return cue_number, "", self.label_edit.text().strip(), self._color


class CardsInspectorWidget(QWidget):
    """Inspector tab with a customizable grid of clickable cue trigger cards."""

    modified = Signal()
    missing_cue_clicked = Signal(str)

    def __init__(
        self,
        on_trigger_cue: Callable[[str], None] | None = None,
        is_special_active: Callable[[str], bool] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._show: Show | None = None
        self._on_trigger_cue = on_trigger_cue
        self._is_special_active = is_special_active
        self._buttons: dict[tuple[int, int], QPushButton] = {}
        self._labels: dict[tuple[int, int], _AutoFitLabel] = {}

        root = QVBoxLayout(self)
        root.setContentsMargins(6, 6, 6, 6)
        root.setSpacing(6)

        # Toolbar
        bar = QHBoxLayout()
        bar.addWidget(QLabel("Rows:"))
        self.rows_spin = QSpinBox()
        self.rows_spin.setRange(1, 8)
        self.rows_spin.setValue(3)
        self.rows_spin.valueChanged.connect(self._on_grid_size_changed)
        bar.addWidget(self.rows_spin)

        bar.addWidget(QLabel("Columns:"))
        self.cols_spin = QSpinBox()
        self.cols_spin.setRange(1, 6)
        self.cols_spin.setValue(4)
        self.cols_spin.valueChanged.connect(self._on_grid_size_changed)
        bar.addWidget(self.cols_spin)

        self.edit_mode_btn = QPushButton("Edit Mode")
        self.edit_mode_btn.setCheckable(True)
        self.edit_mode_btn.setToolTip(
            "When enabled, clicking a card edits its cue assignment instead of firing it."
        )
        bar.addWidget(self.edit_mode_btn)

        self.clear_all_btn = QPushButton("Clear All")
        self.clear_all_btn.setToolTip("Remove all card assignments from the grid.")
        self.clear_all_btn.clicked.connect(self._on_clear_all_clicked)
        bar.addWidget(self.clear_all_btn)

        bar.addStretch(1)

        self.status_label = QLabel("Click to trigger. Enable Edit Mode to edit or drag cards.")
        self.status_label.setStyleSheet("color: #9aa0a6; font-size: 11px;")
        bar.addWidget(self.status_label)
        root.addLayout(bar)

        # Scrollable grid
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.grid_container = _SquareGridContainer(self)
        self.grid_layout = QGridLayout(self.grid_container)
        self.grid_layout.setContentsMargins(4, 4, 4, 4)
        self.grid_layout.setSpacing(8)
        self.grid_layout.setAlignment(Qt.AlignCenter)
        self.scroll.setWidget(self.grid_container)
        root.addWidget(self.scroll, 1)

        self._rebuild_grid()

    def bind_show(self, show: Show) -> None:
        self._show = show
        cfg = show.cards_grid if isinstance(show.cards_grid, dict) else {}
        rows = max(1, min(8, int(cfg.get("rows", 3))))
        cols = max(1, min(10, int(cfg.get("cols", 4))))
        self.rows_spin.blockSignals(True)
        self.cols_spin.blockSignals(True)
        self.rows_spin.setValue(rows)
        self.cols_spin.setValue(cols)
        self.rows_spin.blockSignals(False)
        self.cols_spin.blockSignals(False)
        self._rebuild_grid()

    def set_locked(self, locked: bool) -> None:
        """Lock card editing while keeping card triggering active for live operation."""
        self._locked = bool(locked)
        if self._locked and self.edit_mode_btn.isChecked():
            self.edit_mode_btn.setChecked(False)
        self.edit_mode_btn.setEnabled(not self._locked)
        self.rows_spin.setEnabled(not self._locked)
        self.cols_spin.setEnabled(not self._locked)
        self.clear_all_btn.setEnabled(not self._locked)

    def refresh(self) -> None:
        for (r, c), btn in self._buttons.items():
            self._update_button_display(btn, r, c)

    def _slot_map(self) -> dict[tuple[int, int], dict]:
        """Map displayed (row, col) to slot dicts; reflow overflow slots into empty visible cells
        without mutating their saved (row, col) so expanding the grid restores original placement."""
        if not self._show or not isinstance(self._show.cards_grid, dict):
            return {}
        rows = self.rows_spin.value()
        cols = self.cols_spin.value()
        out: dict[tuple[int, int], dict] = {}
        overflow: list[tuple[int, int, dict]] = []
        for slot in self._show.cards_grid.get("slots", []):
            try:
                r, c = int(slot["row"]), int(slot["col"])
            except (KeyError, TypeError, ValueError):
                continue
            if 0 <= r < rows and 0 <= c < cols and (r, c) not in out:
                out[(r, c)] = slot
            elif slot.get("cue_number") or slot.get("special_id"):
                overflow.append((r, c, slot))
        if overflow:
            overflow.sort(key=lambda t: (t[0], t[1]))
            empty_cells = [
                (r, c) for r in range(rows) for c in range(cols) if (r, c) not in out
            ]
            for (_, _, slot), cell in zip(overflow, empty_cells):
                out[cell] = slot
        return out

    def _set_slot(
        self,
        row: int,
        col: int,
        cue_number: str,
        label: str = "",
        color: str = "",
        special_id: str = "",
    ) -> None:
        if not self._show:
            return
        if not isinstance(self._show.cards_grid, dict):
            self._show.cards_grid = {
                "rows": self.rows_spin.value(),
                "cols": self.cols_spin.value(),
                "slots": [],
            }
        displayed_slot = self._slot_map().get((row, col))
        raw_slots = self._show.cards_grid.get("slots", [])
        slots = [
            s
            for s in raw_slots
            if s is not displayed_slot
            and not (int(s.get("row", -1)) == row and int(s.get("col", -1)) == col)
        ]
        if special_id:
            slot_entry: dict[str, object] = {
                "row": row,
                "col": col,
                "special_id": special_id,
                "cue_number": "",
                "label": label,
            }
            if color:
                slot_entry["color"] = color
            slots.append(slot_entry)
        elif cue_number:
            slot_entry = {"row": row, "col": col, "cue_number": cue_number, "label": label}
            if color:
                slot_entry["color"] = color
            slots.append(slot_entry)
        self._show.cards_grid["slots"] = slots
        self.modified.emit()

    def _find_cue_by_number(self, number: str) -> BaseCue | None:
        if not self._show or not number:
            return None
        target = str(number).strip()
        for cue in self._show.cues:
            if str(cue.number or "").strip() == target:
                return cue
        return None

    def _on_grid_size_changed(self) -> None:
        if self._show is not None:
            if not isinstance(self._show.cards_grid, dict):
                self._show.cards_grid = {"rows": 3, "cols": 4, "slots": []}
            self._show.cards_grid["rows"] = self.rows_spin.value()
            self._show.cards_grid["cols"] = self.cols_spin.value()
            self.modified.emit()
        self._rebuild_grid()

    def _rebuild_grid(self) -> None:
        while self.grid_layout.count():
            item = self.grid_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        self._buttons.clear()
        self._labels.clear()

        for r in range(8):
            self.grid_layout.setRowStretch(r, 0)
        for c in range(10):
            self.grid_layout.setColumnStretch(c, 0)

        rows = self.rows_spin.value()
        cols = self.cols_spin.value()
        for r in range(rows):
            self.grid_layout.setRowStretch(r, 1)
            for c in range(cols):
                self.grid_layout.setColumnStretch(c, 1)
                btn = _CardButton(self, r, c)
                btn.setMinimumSize(32, 32)
                btn.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
                btn.setContextMenuPolicy(Qt.CustomContextMenu)
                btn.clicked.connect(lambda _checked=False, rr=r, cc=c: self._on_card_clicked(rr, cc))
                btn.customContextMenuRequested.connect(
                    lambda pos, rr=r, cc=c, b=btn: self._on_card_context_menu(b, pos, rr, cc)
                )

                btn_layout = QVBoxLayout(btn)
                btn_layout.setContentsMargins(3, 2, 3, 2)
                lbl = _AutoFitLabel()
                btn_layout.addWidget(lbl)

                self._buttons[(r, c)] = btn
                self._labels[(r, c)] = lbl
                self._update_button_display(btn, r, c)
                self.grid_layout.addWidget(btn, r, c)
        self.update_card_square_sizes()

    def update_card_square_sizes(self) -> None:
        rows = self.rows_spin.value()
        cols = self.cols_spin.value()
        if rows <= 0 or cols <= 0 or not self._buttons:
            return
        for r in range(rows):
            self.grid_layout.setRowStretch(r, 1)
        for c in range(cols):
            self.grid_layout.setColumnStretch(c, 1)
        for btn in self._buttons.values():
            btn.setMinimumSize(32, 32)
            btn.setMaximumSize(16777215, 16777215)

    def refresh_cards(self) -> None:
        for (r, c), btn in self._buttons.items():
            self._update_button_display(btn, r, c)

    def add_cues_to_cards(self, cues: list[BaseCue]) -> tuple[int, list[str]]:
        """Auto-populate the next available empty card slot(s) with the given cue(s)."""
        if not self._show or not cues:
            return 0, []
        if not isinstance(self._show.cards_grid, dict):
            self._show.cards_grid = {
                "rows": self.rows_spin.value(),
                "cols": self.cols_spin.value(),
                "slots": [],
            }
        rows = self.rows_spin.value()
        cols = self.cols_spin.value()
        occupied = self._slot_map()
        empty_cells = [
            (r, c)
            for r in range(rows)
            for c in range(cols)
            if (r, c) not in occupied
            or (
                not str(occupied[(r, c)].get("cue_number", "")).strip()
                and not str(occupied[(r, c)].get("special_id", "")).strip()
            )
        ]
        slots = list(self._show.cards_grid.get("slots", []))
        used_nums: set[str] = {
            str(getattr(c, "number", "") or "").strip().upper()
            for c in self._show.cues
            if str(getattr(c, "number", "") or "").strip()
        }
        for s in slots:
            snum = str(s.get("cue_number", "") or "").strip().upper()
            if snum:
                used_nums.add(snum)

        def _next_card_num() -> str:
            n = 1
            while f"C{n}" in used_nums:
                n += 1
            val = f"C{n}"
            used_nums.add(val)
            return val

        added = 0
        auto_numbered = 0
        no_space = 0

        for cue in cues:
            if not empty_cells:
                no_space += 1
                continue
            num = str(getattr(cue, "number", "") or "").strip()
            if not num:
                num = _next_card_num()
                cue.number = num
                auto_numbered += 1
            r, c = empty_cells.pop(0)
            slots = [
                s
                for s in slots
                if not (int(s.get("row", -1)) == r and int(s.get("col", -1)) == c)
            ]
            entry: dict[str, object] = {
                "row": r,
                "col": c,
                "cue_number": num,
                "label": "",
            }
            row_color = str(getattr(cue, "row_color", "") or "").strip()
            if row_color:
                entry["color"] = row_color
            slots.append(entry)
            added += 1

        notes: list[str] = []
        if auto_numbered:
            notes.append(f"{auto_numbered} auto-numbered")
        if no_space:
            notes.append(f"{no_space} didn't fit (grid full)")

        if added > 0:
            self._show.cards_grid["slots"] = slots
            self.modified.emit()
            self.refresh_cards()
            msg = f"Added {added} cue(s) to Cards."
            if notes:
                msg += f" ({', '.join(notes)})"
            self.status_label.setStyleSheet("")
            self.status_label.setText(msg)
        elif notes:
            self.status_label.setStyleSheet("color: #f28b82;")
            self.status_label.setText(f"No cards added ({', '.join(notes)}).")
        return added, notes

    def add_specials_to_cards(self, specials: list[SpecialLXCue]) -> tuple[int, list[str]]:
        """Auto-populate the next available empty card slot(s) with the given Special LX cue(s)."""
        if not self._show or not specials:
            return 0, []
        if not isinstance(self._show.cards_grid, dict):
            self._show.cards_grid = {
                "rows": self.rows_spin.value(),
                "cols": self.cols_spin.value(),
                "slots": [],
            }
        rows = self.rows_spin.value()
        cols = self.cols_spin.value()
        occupied = self._slot_map()
        empty_cells = [
            (r, c)
            for r in range(rows)
            for c in range(cols)
            if (r, c) not in occupied
            or (
                not str(occupied[(r, c)].get("cue_number", "")).strip()
                and not str(occupied[(r, c)].get("special_id", "")).strip()
            )
        ]
        slots = list(self._show.cards_grid.get("slots", []))
        added = 0
        no_space = 0
        for sp in specials:
            if not empty_cells:
                no_space += 1
                continue
            r, c = empty_cells.pop(0)
            slots = [
                s
                for s in slots
                if not (int(s.get("row", -1)) == r and int(s.get("col", -1)) == c)
            ]
            entry: dict[str, object] = {
                "row": r,
                "col": c,
                "special_id": sp.id,
                "cue_number": "",
                "label": "",
            }
            row_color = str(getattr(sp, "row_color", "") or "").strip()
            if row_color:
                entry["color"] = row_color
            slots.append(entry)
            added += 1

        notes: list[str] = []
        if no_space:
            notes.append(f"{no_space} didn't fit (grid full)")
        if added > 0:
            self._show.cards_grid["slots"] = slots
            self.modified.emit()
            self.refresh_cards()
            msg = f"Added {added} Special LX cue(s) to Cards."
            if notes:
                msg += f" ({', '.join(notes)})"
            self.status_label.setStyleSheet("")
            self.status_label.setText(msg)
        elif notes:
            self.status_label.setStyleSheet("color: #f28b82;")
            self.status_label.setText(f"No cards added ({', '.join(notes)}).")
        return added, notes

    def _update_button_display(self, btn: QPushButton, row: int, col: int) -> None:
        lbl = self._labels.get((row, col))
        slot = self._slot_map().get((row, col))
        special_id = str(slot.get("special_id", "")).strip() if slot else ""
        cue_number = str(slot.get("cue_number", "")).strip() if slot else ""
        if not slot or (not cue_number and not special_id):
            if lbl is not None:
                lbl.setText("+ Assign")
                lbl.setStyleSheet("color: #707880; background: transparent; border: none;")
            btn.setStyleSheet(
                "QPushButton { background-color: #23262b; "
                "border: 1px dashed #3d424a; border-radius: 6px; padding: 0px; }"
                "QPushButton:hover { border-color: #5b8cff; }"
            )
            return

        custom_label = str(slot.get("label", "")).strip()
        custom_color = str(slot.get("color", "")).strip()

        if special_id:
            sp = self._show.get_special_lx(special_id) if self._show is not None else None
            title = custom_label or (sp.name if sp is not None else "Missing Special")
            active = bool(self._is_special_active and sp is not None and self._is_special_active(sp.id))
            if lbl is not None:
                badge = "★ ON" if active else "★ SPECIAL"
                lbl.setText(f"{badge}\n{title}")
            if sp is not None:
                bg = QColor(custom_color) if custom_color else (
                    QColor("#1f6f3b") if active else QColor("#3d3220")
                )
                if not bg.isValid():
                    bg = QColor("#1f6f3b") if active else QColor("#3d3220")
                bg_hex = bg.name()
                hover_hex = bg.lighter(118).name()
                press_hex = bg.darker(115).name()
                border_css = "2px solid #3fb950" if active else f"1px solid {bg.lighter(140).name()}"
                text_hex = "#111111" if bg.lightness() > 140 else "#f2f5f9"
                if lbl is not None:
                    lbl.setStyleSheet(
                        f"color: {text_hex}; font-weight: 700; background: transparent; border: none;"
                    )
                btn.setStyleSheet(
                    f"QPushButton {{ background-color: {bg_hex}; "
                    f"border: {border_css}; border-radius: 6px; padding: 0px; }}"
                    f"QPushButton:hover {{ background-color: {hover_hex}; }}"
                    f"QPushButton:pressed {{ background-color: {press_hex}; }}"
                )
            else:
                if lbl is not None:
                    lbl.setStyleSheet("color: #f0b0b0; background: transparent; border: none;")
                btn.setStyleSheet(
                    "QPushButton { background-color: #3a2626; "
                    "border: 1px solid #8c4646; border-radius: 6px; padding: 0px; }"
                    "QPushButton:hover { background-color: #4a2e2e; }"
                )
            return

        num = cue_number
        cue = self._find_cue_by_number(num)
        title = custom_label or (cue.name if cue else "Missing Cue")
        if lbl is not None:
            lbl.setText(f"Q{num}\n{title}")
        if cue is not None:
            bg = QColor(custom_color) if custom_color else None
            if bg is not None and bg.isValid():
                bg_hex = bg.name()
                hover_hex = bg.lighter(118).name()
                press_hex = bg.darker(115).name()
                border_hex = bg.lighter(135).name()
                text_hex = "#111111" if bg.lightness() > 140 else "#f2f5f9"
                if lbl is not None:
                    lbl.setStyleSheet(
                        f"color: {text_hex}; font-weight: 600; background: transparent; border: none;"
                    )
                btn.setStyleSheet(
                    f"QPushButton {{ background-color: {bg_hex}; "
                    f"border: 1px solid {border_hex}; border-radius: 6px; padding: 0px; }}"
                    f"QPushButton:hover {{ background-color: {hover_hex}; }}"
                    f"QPushButton:pressed {{ background-color: {press_hex}; }}"
                )
            else:
                if lbl is not None:
                    lbl.setStyleSheet(
                        "color: #e8eef8; font-weight: 600; background: transparent; border: none;"
                    )
                btn.setStyleSheet(
                    "QPushButton { background-color: #2c3545; "
                    "border: 1px solid #4c6ea8; border-radius: 6px; padding: 0px; }"
                    "QPushButton:hover { background-color: #36445c; border-color: #6f98df; }"
                    "QPushButton:pressed { background-color: #46618c; }"
                )
        else:
            if lbl is not None:
                lbl.setStyleSheet("color: #f0b0b0; background: transparent; border: none;")
            btn.setStyleSheet(
                "QPushButton { background-color: #3a2626; "
                "border: 1px solid #8c4646; border-radius: 6px; padding: 0px; }"
                "QPushButton:hover { background-color: #4a2e2e; }"
            )

    def _swap_slots(self, r1: int, c1: int, r2: int, c2: int) -> None:
        if (r1, c1) == (r2, c2) or not self._show:
            return
        if not isinstance(self._show.cards_grid, dict):
            return
        slot_map = self._slot_map()
        s1 = slot_map.get((r1, c1))
        s2 = slot_map.get((r2, c2))
        if s1 is not None:
            s1["row"], s1["col"] = r2, c2
        if s2 is not None:
            s2["row"], s2["col"] = r1, c1
        self.modified.emit()
        self.refresh_cards()

    def _on_card_clicked(self, row: int, col: int) -> None:
        slot = self._slot_map().get((row, col))
        special_id = str(slot.get("special_id", "")).strip() if slot else ""
        cue_number = str(slot.get("cue_number", "")).strip() if slot else ""
        if self.edit_mode_btn.isChecked() or (not cue_number and not special_id):
            self._assign_card(row, col)
            return

        if special_id:
            sp = self._show.get_special_lx(special_id) if self._show is not None else None
            if sp is None:
                msg = "Card broken: Special LX not found."
                self.status_label.setText(msg)
                self.status_label.setStyleSheet("color: #f28b82; font-weight: 600;")
                return
            self.status_label.setStyleSheet("")
            if self._on_trigger_cue is not None:
                self._on_trigger_cue(sp.id)
            self.refresh_cards()
            is_on = bool(self._is_special_active and self._is_special_active(sp.id))
            self.status_label.setText(f"Special LX {sp.name}: {'ON' if is_on else 'OFF'}")
            return

        cue = self._find_cue_by_number(cue_number)
        if cue is None:
            msg = f"Card broken: Cue '{cue_number}' not found."
            self.status_label.setText(msg)
            self.status_label.setStyleSheet("color: #f28b82; font-weight: 600;")
            self.missing_cue_clicked.emit(cue_number)
            return
        self.status_label.setStyleSheet("")
        if self._on_trigger_cue is not None:
            self._on_trigger_cue(cue.id)
        self.status_label.setText(f"Triggered Q{cue.number} {cue.name}".strip())

    def _on_clear_all_clicked(self) -> None:
        if not self._show or not isinstance(self._show.cards_grid, dict):
            return
        if not self._show.cards_grid.get("slots"):
            self.status_label.setStyleSheet("")
            self.status_label.setText("No cards to clear.")
            return
        reply = QMessageBox.question(
            self,
            "Clear All Cards",
            "Are you sure you want to remove all card assignments?",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return
        self._show.cards_grid["slots"] = []
        self.modified.emit()
        self.refresh_cards()
        self.status_label.setStyleSheet("")
        self.status_label.setText("Cleared all cards.")

    def _on_card_context_menu(self, btn: QPushButton, pos, row: int, col: int) -> None:
        menu = QMenu(btn)
        assign_action = menu.addAction("Assign Cue…")
        clear_action = menu.addAction("Clear Card")
        chosen = menu.exec(btn.mapToGlobal(pos))
        if chosen is assign_action:
            self._assign_card(row, col)
        elif chosen is clear_action:
            self._set_slot(row, col, "", "")
            self.refresh_cards()

    def _assign_card(self, row: int, col: int) -> None:
        if not self._show:
            return
        slot = self._slot_map().get((row, col)) or {}
        dlg = _AssignCardDialog(
            self._show.cues,
            specials=self._show.special_lx_cues,
            current_number=str(slot.get("cue_number", "")),
            current_special_id=str(slot.get("special_id", "")),
            current_label=str(slot.get("label", "")),
            current_color=str(slot.get("color", "")),
            parent=self,
        )
        if dlg.exec() == QDialog.Accepted:
            num, sp_id, label, color = dlg.result_values()
            if sp_id and not color:
                sp = self._show.get_special_lx(sp_id)
                if sp is not None:
                    color = str(getattr(sp, "row_color", "") or "").strip()
            elif num and not color:
                linked = self._find_cue_by_number(num)
                if linked is not None:
                    color = str(getattr(linked, "row_color", "") or "").strip()
            self._set_slot(row, col, num, label, color, special_id=sp_id)
            self.refresh_cards()
