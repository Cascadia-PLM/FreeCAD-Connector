"""Three-column property diff with per-row apply toggles (port of SyncPropertiesDialog)."""
from __future__ import annotations

from typing import List, Optional

from ..plm.property_sync import PropertyDiffRow
from .qt import QtCore, QtWidgets, main_window

Qt = QtCore.Qt


class SyncPropertiesDialog(QtWidgets.QDialog):
    def __init__(self, header_label: str, rows: List[PropertyDiffRow],
                 parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(parent or main_window())
        self.rows = rows
        self.setWindowTitle("Sync Properties")
        self.resize(640, 420)
        layout = QtWidgets.QVBoxLayout(self)
        header = QtWidgets.QLabel(header_label)
        header.setWordWrap(True)
        layout.addWidget(header)

        self._table = QtWidgets.QTableWidget(len(rows), 5)
        self._table.setHorizontalHeaderLabels(["", "Field", "FreeCAD", "Cascadia", "Action"])
        self._table.verticalHeader().setVisible(False)
        self._table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
        hdr = self._table.horizontalHeader()
        hdr.setSectionResizeMode(QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(2, QtWidgets.QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(3, QtWidgets.QHeaderView.ResizeMode.Stretch)
        for r, row in enumerate(rows):
            check = QtWidgets.QTableWidgetItem()
            check.setFlags(Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled)
            apply = row.apply and row.direction != "same"
            row.apply = apply
            check.setCheckState(Qt.CheckState.Checked if apply else Qt.CheckState.Unchecked)
            self._table.setItem(r, 0, check)
            for c, text in enumerate([row.label, row.cad_value or "", row.plm_value or "", row.action_label], 1):
                item = QtWidgets.QTableWidgetItem(text)
                item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
                self._table.setItem(r, c, item)
        layout.addWidget(self._table, 1)

        bottom = QtWidgets.QHBoxLayout()
        self._status = QtWidgets.QLabel("")
        self._status.setStyleSheet("color: gray;")
        bottom.addWidget(self._status, 1)
        self._apply_btn = QtWidgets.QPushButton("Apply")
        self._apply_btn.setDefault(True)
        self._apply_btn.clicked.connect(self._on_apply)
        cancel = QtWidgets.QPushButton("Cancel")
        cancel.clicked.connect(self.reject)
        bottom.addWidget(self._apply_btn)
        bottom.addWidget(cancel)
        layout.addLayout(bottom)

        if all(r.direction == "same" for r in rows):
            self._status.setText("Everything is in sync.")
            self._apply_btn.setEnabled(False)

    def _on_apply(self) -> None:
        for r, row in enumerate(self.rows):
            item = self._table.item(r, 0)
            row.apply = bool(item and item.checkState() == Qt.CheckState.Checked)
        self.accept()
