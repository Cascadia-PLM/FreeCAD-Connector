"""BOM comparison for Push: what would change in Cascadia, line by line."""
from __future__ import annotations

from typing import List, Optional, Tuple

from ..plm.bom_push import ADD, CHANGE, CONFLICT, REMOVE, SAME, UNAVAILABLE, UNLINKED, BomPlan, BomRow
from ..plm.models import dec_str
from .qt import QtCore, QtWidgets, main_window, set_status_label

Qt = QtCore.Qt

_LABELS = {ADD: "Add", CHANGE: "Change quantity", REMOVE: "Remove", SAME: "No change",
           UNLINKED: "Left out", UNAVAILABLE: "Left out", CONFLICT: "Left as is"}
_ORDER = (UNLINKED, UNAVAILABLE, CONFLICT, ADD, CHANGE, REMOVE, SAME)


class PushDialog(QtWidgets.QDialog):
    """``plans[0]`` is the assembly being pushed, the rest its sub-assemblies."""

    def __init__(self, plans: List[BomPlan], notes: List[str], can_send_structure: bool,
                 parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(parent or main_window())
        self._plans = plans
        self._can_send_structure = can_send_structure
        self._cells: List[Tuple[QtWidgets.QTreeWidgetItem, BomRow]] = []  # the rows that can be ticked
        self.setWindowTitle("Push")
        self.resize(920, 520)
        layout = QtWidgets.QVBoxLayout(self)

        header = f"BOM of {plans[0].title}"
        if len(plans) > 1:
            n = len(plans) - 1
            header += f", and {n} sub-assembl{'y' if n == 1 else 'ies'}"
        layout.addWidget(QtWidgets.QLabel(header))

        self._tree = QtWidgets.QTreeWidget()
        self._tree.setHeaderLabels(["Action", "Item", "Name", "Cascadia qty", "CAD qty", "Note"])
        self._tree.setRootIsDecorated(len(plans) > 1)
        self._tree.setAlternatingRowColors(True)
        for plan in plans:
            self._add_plan(plan, flat=len(plans) == 1)
        for c in range(5):
            self._tree.resizeColumnToContents(c)
        layout.addWidget(self._tree, 1)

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
        cancel = QtWidgets.QPushButton("Cancel" if self._cells or can_send_structure else "Close")
        cancel.clicked.connect(self.reject)
        bottom.addWidget(self._push_btn)
        bottom.addWidget(cancel)
        layout.addLayout(bottom)

        self._tree.itemChanged.connect(lambda _item, _column: self._refresh())
        self._refresh()

    def _add_plan(self, plan: BomPlan, flat: bool) -> None:
        parent = self._tree.invisibleRootItem()
        rows = sorted(plan.rows, key=lambda r: (_ORDER.index(r.action), r.item_number or r.label))
        can_write = plan.blocked_reason is None
        if not flat:
            note = "No changes" if plan.in_sync else plan.blocked_reason or ""
            parent = self._line(parent, ["", plan.link.item_number or "", plan.item.name if plan.item else "",
                                         "", "", note])
            font = parent.font(1)
            font.setBold(True)
            for c in range(self._tree.columnCount()):
                parent.setFont(c, font)
        for row in rows:
            cell = self._line(parent, [_LABELS[row.action], row.item_number or "", row.name or row.label,
                                       dec_str(row.plm_quantity) or "",
                                       "" if row.cad_quantity is None else str(row.cad_quantity), row.note])
            if row.writable and can_write:
                cell.setFlags(cell.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                cell.setCheckState(0, Qt.CheckState.Checked if row.selected else Qt.CheckState.Unchecked)
                self._cells.append((cell, row))
        if not flat:
            parent.setExpanded(not plan.in_sync)

    @staticmethod
    def _line(parent: QtWidgets.QTreeWidgetItem, texts: List[str]) -> QtWidgets.QTreeWidgetItem:
        cell = QtWidgets.QTreeWidgetItem(parent, texts)
        cell.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
        for c, text in enumerate(texts):
            cell.setToolTip(c, text)
        return cell

    def _refresh(self) -> None:
        n = sum(1 for cell, _ in self._cells if cell.checkState(0) == Qt.CheckState.Checked)
        if n:
            self._push_btn.setText(f"Push {n} change{'' if n == 1 else 's'}")
        else:
            self._push_btn.setText("Send CAD structure" if self._can_send_structure else "Push")
        self._push_btn.setEnabled(bool(n) or self._can_send_structure)
        blocked = [p for p in self._plans if p.blocked_reason and not p.in_sync]
        if all(p.in_sync for p in self._plans):
            set_status_label(self._status, "The BOM matches the CAD assembly.", is_error=False)
        elif len(blocked) == 1:
            set_status_label(self._status, blocked[0].blocked_reason or "")
        elif blocked:
            set_status_label(self._status, f"{len(blocked)} assemblies cannot be pushed now; see their notes.")
        else:
            set_status_label(self._status, "", is_error=False)

    def _on_push(self) -> None:
        for cell, row in self._cells:
            row.selected = cell.checkState(0) == Qt.CheckState.Checked
        self.accept()
