"""Inspector tab for Web Remote PIN authentication, User Manager, and Access Log."""

from __future__ import annotations

import uuid
from typing import Any

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QPushButton,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from core.show_model import Show
from core.web_remote import WebRemoteServer


class RemoteAccessInspectorWidget(QWidget):
    """Manage Web Remote PIN protection, per-user PINs, active sessions, and access log."""

    modified = Signal()

    def __init__(self, web_remote: WebRemoteServer | None = None, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._show: Show | None = None
        self._web_remote = web_remote
        self._locked: bool = False
        self._populating: bool = False
        self._last_log_count: int = -1

        root = QVBoxLayout(self)
        root.setContentsMargins(8, 6, 8, 6)
        root.setSpacing(6)

        # Top control bar
        top = QHBoxLayout()
        self.pin_enable_chk = QCheckBox("Require PIN for Web Remote")
        self.pin_enable_chk.setToolTip(
            "When enabled, Web Remote clients must unlock with an enabled user's PIN."
        )
        self.pin_enable_chk.toggled.connect(self._on_pin_enabled_toggled)
        top.addWidget(self.pin_enable_chk)

        self.status_lbl = QLabel("")
        self.status_lbl.setStyleSheet("color: #9aa0a6; font-size: 11px;")
        top.addWidget(self.status_lbl, 1)

        self.revoke_btn = QPushButton("Log Out All Devices")
        self.revoke_btn.setToolTip("Invalidate all active Web Remote sessions immediately.")
        self.revoke_btn.clicked.connect(self._on_revoke_all)
        top.addWidget(self.revoke_btn)
        root.addLayout(top)

        splitter = QSplitter(Qt.Horizontal)

        # Left: Users table
        left = QWidget()
        left_l = QVBoxLayout(left)
        left_l.setContentsMargins(0, 0, 0, 0)
        left_l.setSpacing(4)
        u_bar = QHBoxLayout()
        u_lbl = QLabel("Users & PINs:")
        u_lbl.setStyleSheet("font-weight: 700;")
        u_bar.addWidget(u_lbl, 1)
        self.add_user_btn = QPushButton("+ Add User")
        self.add_user_btn.clicked.connect(self._on_add_user)
        self.rem_user_btn = QPushButton("Remove")
        self.rem_user_btn.clicked.connect(self._on_remove_user)
        u_bar.addWidget(self.add_user_btn)
        u_bar.addWidget(self.rem_user_btn)
        left_l.addLayout(u_bar)

        self.users_table = QTableWidget(0, 3)
        self.users_table.setHorizontalHeaderLabels(["On", "Name", "PIN"])
        self.users_table.verticalHeader().setVisible(False)
        self.users_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.users_table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.users_table.itemChanged.connect(self._on_user_item_changed)
        uhdr = self.users_table.horizontalHeader()
        uhdr.setSectionResizeMode(0, QHeaderView.Fixed)
        self.users_table.setColumnWidth(0, 38)
        uhdr.setSectionResizeMode(1, QHeaderView.Stretch)
        uhdr.setSectionResizeMode(2, QHeaderView.Fixed)
        self.users_table.setColumnWidth(2, 100)
        left_l.addWidget(self.users_table, 1)

        # Right: Access log table
        right = QWidget()
        right_l = QVBoxLayout(right)
        right_l.setContentsMargins(0, 0, 0, 0)
        right_l.setSpacing(4)
        l_bar = QHBoxLayout()
        l_lbl = QLabel("Access Log:")
        l_lbl.setStyleSheet("font-weight: 700;")
        l_bar.addWidget(l_lbl, 1)
        self.clear_log_btn = QPushButton("Clear Log")
        self.clear_log_btn.clicked.connect(self._on_clear_log)
        l_bar.addWidget(self.clear_log_btn)
        right_l.addLayout(l_bar)

        self.log_table = QTableWidget(0, 4)
        self.log_table.setHorizontalHeaderLabels(["Time", "User", "IP", "Event"])
        self.log_table.verticalHeader().setVisible(False)
        self.log_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.log_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        lhdr = self.log_table.horizontalHeader()
        lhdr.setSectionResizeMode(0, QHeaderView.Fixed)
        self.log_table.setColumnWidth(0, 68)
        lhdr.setSectionResizeMode(1, QHeaderView.Interactive)
        self.log_table.setColumnWidth(1, 100)
        lhdr.setSectionResizeMode(2, QHeaderView.Interactive)
        self.log_table.setColumnWidth(2, 110)
        lhdr.setSectionResizeMode(3, QHeaderView.Stretch)
        right_l.addWidget(self.log_table, 1)

        splitter.addWidget(left)
        splitter.addWidget(right)
        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 2)
        root.addWidget(splitter, 1)

        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(1000)
        self._poll_timer.timeout.connect(self.refresh_log)
        self._poll_timer.start()

    def set_web_remote(self, web_remote: WebRemoteServer | None) -> None:
        self._web_remote = web_remote
        self._update_status_label()
        self.refresh_log()

    def bind_show(self, show: Show) -> None:
        self._show = show
        self.refresh()

    def set_locked(self, locked: bool) -> None:
        self._locked = bool(locked)
        for w in (self.pin_enable_chk, self.add_user_btn, self.rem_user_btn, self.revoke_btn):
            w.setEnabled(not self._locked)
        self.users_table.setEditTriggers(
            QAbstractItemView.NoEditTriggers
            if self._locked
            else (QAbstractItemView.DoubleClicked | QAbstractItemView.EditKeyPressed)
        )

    def _update_status_label(self) -> None:
        if self._show is None:
            self.status_lbl.setText("")
            return
        url = self._web_remote.url if self._web_remote is not None else ""
        enabled = bool(getattr(self._show.settings, "web_remote_pin_enabled", False))
        users = getattr(self._show.settings, "web_remote_users", None) or []
        active_users = sum(
            1 for u in users if isinstance(u, dict) and bool(u.get("enabled", True)) and str(u.get("pin", "")).strip()
        )
        if enabled and active_users == 0:
            self.status_lbl.setStyleSheet("color: #f59e0b; font-size: 11px;")
            self.status_lbl.setText(f"PIN enabled but no active user has a PIN (currently open) • {url}")
        elif enabled:
            self.status_lbl.setStyleSheet("color: #50C878; font-size: 11px;")
            self.status_lbl.setText(f"Protected ({active_users} active user(s)) • {url}")
        else:
            self.status_lbl.setStyleSheet("color: #9aa0a6; font-size: 11px;")
            self.status_lbl.setText(f"Open access (no PIN required) • {url}")

    def refresh(self) -> None:
        if self._show is None:
            return
        self._populating = True
        try:
            self.pin_enable_chk.blockSignals(True)
            self.pin_enable_chk.setChecked(bool(getattr(self._show.settings, "web_remote_pin_enabled", False)))
            self.pin_enable_chk.blockSignals(False)

            users = getattr(self._show.settings, "web_remote_users", None)
            if not isinstance(users, list):
                users = []
                self._show.settings.web_remote_users = users
            self.users_table.blockSignals(True)
            self.users_table.setRowCount(len(users))
            for r, u in enumerate(users):
                if not isinstance(u, dict):
                    continue
                chk_it = QTableWidgetItem()
                chk_it.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled | Qt.ItemIsSelectable)
                chk_it.setCheckState(Qt.Checked if bool(u.get("enabled", True)) else Qt.Unchecked)
                chk_it.setData(Qt.UserRole, str(u.get("id", "")))
                self.users_table.setItem(r, 0, chk_it)

                name_it = QTableWidgetItem(str(u.get("name", "User")))
                name_it.setData(Qt.UserRole, str(u.get("id", "")))
                self.users_table.setItem(r, 1, name_it)

                pin_it = QTableWidgetItem(str(u.get("pin", "")))
                pin_it.setData(Qt.UserRole, str(u.get("id", "")))
                pin_it.setTextAlignment(Qt.AlignCenter)
                self.users_table.setItem(r, 2, pin_it)
            self.users_table.blockSignals(False)
        finally:
            self._populating = False
        self._update_status_label()
        self.refresh_log()

    def refresh_log(self) -> None:
        if not self.isVisible() or self._web_remote is None:
            return
        entries = self._web_remote.get_access_log()
        if len(entries) == self._last_log_count and self.log_table.rowCount() == len(entries):
            return
        self._last_log_count = len(entries)
        self.log_table.setRowCount(len(entries))
        for r, entry in enumerate(reversed(entries)):
            self.log_table.setItem(r, 0, QTableWidgetItem(str(entry.get("time", ""))))
            self.log_table.setItem(r, 1, QTableWidgetItem(str(entry.get("user", ""))))
            self.log_table.setItem(r, 2, QTableWidgetItem(str(entry.get("ip", ""))))
            self.log_table.setItem(r, 3, QTableWidgetItem(str(entry.get("event", ""))))

    def _on_pin_enabled_toggled(self, checked: bool) -> None:
        if self._populating or self._show is None or self._locked:
            return
        self._show.settings.web_remote_pin_enabled = bool(checked)
        if not checked and self._web_remote is not None:
            self._web_remote.revoke_all_sessions()
        self._update_status_label()
        self.modified.emit()

    def _on_add_user(self) -> None:
        if self._show is None or self._locked:
            return
        users = self._show.settings.web_remote_users
        if not isinstance(users, list):
            users = []
            self._show.settings.web_remote_users = users
        idx = len(users) + 1
        users.append({"id": uuid.uuid4().hex[:8], "name": f"User {idx}", "pin": f"{1000 + idx}", "enabled": True})
        self.refresh()
        self.modified.emit()

    def _on_remove_user(self) -> None:
        if self._show is None or self._locked:
            return
        row = self.users_table.currentRow()
        users = self._show.settings.web_remote_users
        if not isinstance(users, list) or not (0 <= row < len(users)):
            return
        name = str(users[row].get("name", "User"))
        if QMessageBox.question(self, "Remove User", f"Remove Web Remote user '{name}'?") != QMessageBox.Yes:
            return
        users.pop(row)
        if self._web_remote is not None:
            self._web_remote.revoke_all_sessions()
        self.refresh()
        self.modified.emit()

    def _on_user_item_changed(self, item: QTableWidgetItem) -> None:
        if self._populating or self._show is None or self._locked:
            return
        row = item.row()
        users = self._show.settings.web_remote_users
        if not isinstance(users, list) or not (0 <= row < len(users)):
            return
        u = users[row]
        col = item.column()
        if col == 0:
            u["enabled"] = item.checkState() == Qt.Checked
            if not u["enabled"] and self._web_remote is not None:
                self._web_remote.revoke_all_sessions()
        elif col == 1:
            u["name"] = item.text().strip() or "User"
        elif col == 2:
            u["pin"] = item.text().strip()
            if self._web_remote is not None:
                self._web_remote.revoke_all_sessions()
        self._update_status_label()
        self.modified.emit()

    def _on_revoke_all(self) -> None:
        if self._web_remote is not None:
            self._web_remote.revoke_all_sessions()
            self._web_remote._log_access("Host", "local", "LOGOUT ALL")
            self.refresh_log()

    def _on_clear_log(self) -> None:
        if self._web_remote is not None:
            self._web_remote.clear_access_log()
            self._last_log_count = -1
            self.refresh_log()
