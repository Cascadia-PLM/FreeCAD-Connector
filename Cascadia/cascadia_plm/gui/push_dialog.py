"""BOM comparison for Push: what would change in Cascadia, line by line."""
from __future__ import annotations

from typing import List, Optional

from ..plm.bom_push import ADD, CHANGE, CONFLICT, REMOVE, SAME, UNAVAILABLE, UNLINKED, BomPlan
from ..plm.models import dec_str
from .qt import QtCore, QtWidgets, main_window, set_status_label

Qt = QtCore.Qt

_LABELS = {ADD: "Add", CHANGE: "Change quantity", REMOVE: "Remove", SAME: "No change",
           UNLINKED: "Left out", UNAVAILABLE: "Left out", CONFLICT: "Left as is"}
_ORDER = (UNLINKED, UNAVAILABLE, CONFLICT, ADD, CHANGE, REMOVE, SAME)


class PushDialog(QtWidgets.QDialog):
    def __init__(self, plan: BomPlan, notes: List[str], can_send_structure: bool,
                 parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(parent or main_window())
        self._plan = plan
        self._can_send_structure = can_send_structure
        self._rows = sorted(plan.rows, key=lambda r: (_ORDER.index(r.action), r.item_number or r.label))
        self.setWindowTitle("Push")
        self.resize(860, 480)
        layout = QtWidgets.QVBoxLayout(self)

        item = plan.item
        header = QtWidgets.QLabel(f"BOM of {item.item_number} — {item.name}" if item else "BOM")
        layout.addWidget(header)

        self._table = QtWidgets.QTableWidget(len(self._rows), 7)
        self._table.setHorizontalHeaderLabels(["", "Action", "Item", "Name", "Cascadia qty", "CAD qty", "Note"])
        self._table.verticalHeader().setVisible(False)
        self._table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
        hdr = self._table.horizontalHeader()
        hdr.setSectionResizeMode(QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(6, QtWidgets.QHeaderView.ResizeMode.Stretch)
        writable = plan.blocked_reason is None
        for r, row in enumerate(self._rows):
            check = QtWidgets.QTableWidgetItem()
            check.setFlags(Qt.ItemFlag.ItemIsEnabled)
            if row.writable and writable:
                check.setFlags(Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled)
                check.setCheckState(Qt.CheckState.Checked if row.selected else Qt.CheckState.Unchecked)
            self._table.setItem(r, 0, check)
            texts = [_LABELS[row.action], row.item_number or "", row.name or row.label,
                     dec_str(row.plm_quantity) or "", "" if row.cad_quantity is None else str(row.cad_quantity),
                     row.note]
            for c, text in enumerate(texts, 1):
                cell = QtWidgets.QTableWidgetItem(text)
                cell.setToolTip(text)
                cell.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
                self._table.setItem(r, c, cell)
        layout.addWidget(self._table, 1)

        if notes:
            label = QtWidgets.QLabel("\n".join(notes))
            label.setWordWrap(True)
            label.setStyleSheet("color: gray;")
            layout.addWidget(label)

        bottom = QtWidgets.QHBoxLayout()
        self._status = QtWidgets.QLabel("")
        self._status.setWordWrap(True)
        bottom.addWidget(self._status, 1)
        self._push_btn = QtWidgets.QPushButton("Push")
        self._push_btn.setDefault(True)
        self._push_btn.clicked.connect(self._on_push)
        cancel = QtWidgets.QPushButton("Cancel" if writable else "Close")
        cancel.clicked.connect(self.reject)
        bottom.addWidget(self._push_btn)
        bottom.addWidget(cancel)
        layout.addLayout(bottom)

        self._table.itemChanged.connect(lambda _item: self._refresh())
        self._refresh()

    def _checked(self, r: int) -> bool:
        item = self._table.item(r, 0)
        return bool(item is not None and item.flags() & Qt.ItemFlag.ItemIsUserCheckable
                    and item.checkState() == Qt.CheckState.Checked)

    def _refresh(self) -> None:
        if self._plan.blocked_reason:
            self._push_btn.setEnabled(False)
            set_status_label(self._status, self._plan.blocked_reason)
            return
        n = sum(1 for r in range(len(self._rows)) if self._checked(r))
        if n:
            self._push_btn.setText(f"Push {n} change{'' if n == 1 else 's'}")
        else:
            self._push_btn.setText("Send CAD structure" if self._can_send_structure else "Push")
        self._push_btn.setEnabled(bool(n) or self._can_send_structure)
        in_sync = all(row.action == SAME for row in self._rows)
        set_status_label(self._status, "The BOM matches the CAD assembly." if in_sync else "", is_error=False)

    def _on_push(self) -> None:
        for r, row in enumerate(self._rows):
            row.selected = self._checked(r)
        self.accept()
