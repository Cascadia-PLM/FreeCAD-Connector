"""BOM comparison for Push: what would change in Cascadia, line by line."""
from __future__ import annotations

from typing import Dict, List, Optional, Tuple

from ..plm.bom_push import ADD, CHANGE, CONFLICT, REMOVE, SAME, UNAVAILABLE, UNLINKED, BomPlan, BomRow
from ..plm.context_catalog import ContextCatalog, DesignEntry
from ..plm.models import dec_str
from .async_task import run_in_background
from .qt import QtCore, QtWidgets, main_window, set_status_label

Qt = QtCore.Qt

_LABELS = {ADD: "Add", CHANGE: "Change quantity", REMOVE: "Remove", SAME: "No change",
           UNLINKED: "Left out", UNAVAILABLE: "Left out", CONFLICT: "Left as is"}
_PART_TYPES = ("Manufacture", "Purchase", "Phantom")
_ORDER = (UNLINKED, UNAVAILABLE, CONFLICT, ADD, CHANGE, REMOVE, SAME)


class PushDialog(QtWidgets.QDialog):
    """``plans[0]`` is the assembly being pushed, the rest its sub-assemblies."""

    def __init__(self, plans: List[BomPlan], notes: List[str], can_send_structure: bool,
                 catalog: Optional[ContextCatalog] = None, design_id: Optional[str] = None, where: str = "",
                 parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(parent or main_window())
        self._plans = plans
        self._can_send_structure = can_send_structure
        self._cells: List[Tuple[QtWidgets.QTreeWidgetItem, BomRow]] = []  # the rows that can be ticked
        self._types: Dict[str, List[QtWidgets.QComboBox]] = {}  # part type pickers by component
        self._catalog = catalog
        self._design_id = design_id
        self._designs: List[DesignEntry] = []
        self._place_problem = ""  # why nothing can be created in the picked design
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

        self._place = QtWidgets.QComboBox()
        self._place.addItem(f"Same place as the assembly ({where})")
        if self._types:
            row = QtWidgets.QHBoxLayout()
            row.addWidget(QtWidgets.QLabel("Create new items in"))
            row.addWidget(self._place, 1)
            layout.addLayout(row)
            if catalog is not None:
                run_in_background(self, catalog.get_designs, self._on_designs)
            self._place.currentIndexChanged.connect(self._on_place_changed)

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

        self._tree.itemChanged.connect(self._on_item_changed)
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
            new = row.new_item
            creatable = new is not None and not new.problem and can_write
            note = row.note if new is None or creatable else new.problem or "Not in Cascadia yet."
            cell = self._line(parent, ["Create item" if creatable else _LABELS[row.action], row.item_number or "",
                                       row.name or row.label, dec_str(row.plm_quantity) or "",
                                       "" if row.cad_quantity is None else str(row.cad_quantity), note])
            if creatable and new is not None:
                picker = QtWidgets.QComboBox()
                picker.addItems(_PART_TYPES)
                picker.setEnabled(False)
                picker.currentIndexChanged.connect(lambda i, key=new.key: self._on_type_changed(key, i))
                self._tree.setItemWidget(cell, 1, picker)
                self._types.setdefault(new.key, []).append(picker)
            if (row.writable or creatable) and can_write:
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

    # ---- creating items ----

    @property
    def new_item_design_id(self) -> Optional[str]:
        """The design picked for new items; None = where the assembly is."""
        i = self._place.currentIndex() - 1
        return self._designs[i].id if 0 <= i < len(self._designs) else None

    def _on_designs(self, designs, error) -> None:
        if error is not None:
            return  # the assembly's own design stays on offer
        self._designs = [d for d in designs if d.id != self._design_id]
        self._place.addItems([f"{d.label} · main" for d in self._designs])

    def _on_place_changed(self, _index: int) -> None:
        design_id, self._place_problem = self.new_item_design_id, ""
        if design_id is not None and self._catalog is not None:
            catalog = self._catalog
            self._place_problem = "Checking that design…"

            def done(choices, error) -> None:
                if self.new_item_design_id != design_id:
                    return  # another one was picked meanwhile
                if error is not None:
                    self._place_problem = str(error)
                elif not any(c.branch_name == "main" and c.selectable for c in choices):
                    self._place_problem = "That design is under change control. Use New Part to create items in it."
                else:
                    self._place_problem = ""
                self._refresh()

            run_in_background(self, lambda: catalog.get_branch_choices(design_id), done)
        self._refresh()

    def _on_type_changed(self, key: str, index: int) -> None:
        for picker in self._types[key]:
            picker.setCurrentIndex(index)

    def _on_item_changed(self, changed: QtWidgets.QTreeWidgetItem, _column: int) -> None:
        # One component has one item, in however many assemblies it is used.
        new = next((row.new_item for cell, row in self._cells if cell is changed), None)
        if new is not None:
            state = changed.checkState(0)
            for cell, row in self._cells:
                if row.new_item is new and cell.checkState(0) != state:
                    cell.setCheckState(0, state)
            for picker in self._types[new.key]:
                picker.setEnabled(state == Qt.CheckState.Checked)
        self._refresh()

    def _refresh(self) -> None:
        ticked = [row for cell, row in self._cells if cell.checkState(0) == Qt.CheckState.Checked]
        n, creating = len(ticked), len({row.new_item.key for row in ticked if row.new_item is not None})
        self._place.setEnabled(bool(creating))
        if n:
            push = f"ush {n} change{'' if n == 1 else 's'}"
            self._push_btn.setText(f"Create {creating} item{'' if creating == 1 else 's'} and p{push}" if creating
                                   else "P" + push)
        else:
            self._push_btn.setText("Send CAD structure" if self._can_send_structure else "Push")
        self._push_btn.setEnabled(bool(n) or self._can_send_structure)
        if creating and self._place_problem:
            self._push_btn.setEnabled(False)
            set_status_label(self._status, self._place_problem)
            return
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
            if row.new_item is not None:
                row.new_item.selected = row.selected
                row.new_item.part_type = self._types[row.new_item.key][0].currentText()
        self.accept()
