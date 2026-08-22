"""Create a Cascadia Part for the active document (port of NewPartDialog).

Chooses its design and where the work goes (main / ECO / workspace) inline -
including creating an ECO on the spot when the design is under change control.
"""
from __future__ import annotations

from typing import List, Optional

from ..plm.client import CascadiaApiClient
from ..plm.context_catalog import BranchChoice, ContextCatalog, DesignEntry
from ..plm.logger import Logger
from ..plm.models import CreateChangeOrderRequest
from .async_task import run_in_background
from .new_eco_dialog import NewEcoDialog
from .qt import QtWidgets, main_window
from .widgets import StatusLabel


class NewPartDialog(QtWidgets.QDialog):
    def __init__(self, api: CascadiaApiClient, catalog: ContextCatalog, logger: Logger, file_name: str,
                 suggested_name: str, suggested_material: Optional[str], prefer_design_id: Optional[str],
                 default_export_step: bool, default_thumbnail: bool,
                 parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(parent or main_window())
        self._api = api
        self._catalog = catalog
        self._logger = logger
        self._designs: List[DesignEntry] = []
        self._choices: List[BranchChoice] = []

        self.setWindowTitle("New Part in Cascadia")
        self.setMinimumWidth(520)
        layout = QtWidgets.QVBoxLayout(self)
        file_lbl = QtWidgets.QLabel(f"File: {file_name}")
        file_lbl.setStyleSheet("color: gray;")
        layout.addWidget(file_lbl)

        form = QtWidgets.QFormLayout()
        self._design = QtWidgets.QComboBox()
        self._design.currentIndexChanged.connect(self._on_design_changed)
        form.addRow("Design", self._design)

        branch_row = QtWidgets.QHBoxLayout()
        self._branch = QtWidgets.QComboBox()
        branch_row.addWidget(self._branch, 1)
        self._new_eco = QtWidgets.QPushButton("New ECO…")
        self._new_eco.clicked.connect(self._on_new_eco)
        branch_row.addWidget(self._new_eco)
        form.addRow("Work on", branch_row)

        num_row = QtWidgets.QHBoxLayout()
        self._item_number = QtWidgets.QLineEdit()
        self._item_number.setEnabled(False)
        num_row.addWidget(self._item_number, 1)
        self._auto_number = QtWidgets.QCheckBox("Auto")
        self._auto_number.setChecked(True)
        self._auto_number.toggled.connect(lambda on: self._item_number.setEnabled(not on))
        num_row.addWidget(self._auto_number)
        form.addRow("Item number", num_row)

        self._name = QtWidgets.QLineEdit(suggested_name)
        form.addRow("Name", self._name)
        self._part_type = QtWidgets.QComboBox()
        self._part_type.addItems(["Manufacture", "Purchase", "Phantom"])
        form.addRow("Part type", self._part_type)
        self._material = QtWidgets.QLineEdit(suggested_material or "")
        form.addRow("Material", self._material)
        layout.addLayout(form)

        line = QtWidgets.QFrame()
        line.setFrameShape(QtWidgets.QFrame.Shape.HLine)
        layout.addWidget(line)
        self._upload_file = QtWidgets.QCheckBox("Upload the FreeCAD file")
        self._upload_file.setChecked(True)
        self._export_step = QtWidgets.QCheckBox("Export STEP for the web 3D viewer")
        self._export_step.setChecked(default_export_step)
        self._thumbnail = QtWidgets.QCheckBox("Upload preview thumbnail")
        self._thumbnail.setChecked(default_thumbnail)
        for w in (self._upload_file, self._export_step, self._thumbnail):
            layout.addWidget(w)

        self._status = StatusLabel()
        layout.addWidget(self._status)

        row = QtWidgets.QHBoxLayout()
        row.addStretch(1)
        create = QtWidgets.QPushButton("Create")
        create.setDefault(True)
        create.clicked.connect(self._on_create)
        cancel = QtWidgets.QPushButton("Cancel")
        cancel.clicked.connect(self.reject)
        row.addWidget(create)
        row.addWidget(cancel)
        layout.addLayout(row)

        self._prefer_design_id = prefer_design_id
        self._load_designs()
        self._name.setFocus()

    # ---- outputs ----

    @property
    def item_number(self) -> Optional[str]:
        return None if self._auto_number.isChecked() else self._item_number.text().strip()

    @property
    def item_name(self) -> str:
        return self._name.text().strip()

    @property
    def part_type(self) -> str:
        return self._part_type.currentText() or "Manufacture"

    @property
    def material(self) -> Optional[str]:
        return self._material.text().strip() or None

    @property
    def upload_file(self) -> bool:
        return self._upload_file.isChecked()

    @property
    def export_step(self) -> bool:
        return self._export_step.isChecked()

    @property
    def upload_thumbnail(self) -> bool:
        return self._thumbnail.isChecked()

    @property
    def selected_design(self) -> Optional[DesignEntry]:
        i = self._design.currentIndex()
        return self._designs[i] if 0 <= i < len(self._designs) else None

    @property
    def selected_branch(self) -> Optional[BranchChoice]:
        i = self._branch.currentIndex()
        return self._choices[i] if 0 <= i < len(self._choices) else None

    # ---- loading ----

    def _load_designs(self) -> None:
        def done(designs, error):
            if error is not None:
                self._logger.error("Design load failed", error)
                self._status.show_error(str(error))
                return
            self._designs = designs
            self._design.blockSignals(True)
            self._design.clear()
            for d in designs:
                self._design.addItem(d.label)
            self._design.blockSignals(False)
            pick = next((i for i, d in enumerate(designs) if d.id == self._prefer_design_id), None)
            if pick is None:
                pick = next((i for i, d in enumerate(designs) if d.design_type != "Library"), 0 if designs else -1)
            if pick is not None and pick >= 0:
                self._design.setCurrentIndex(pick)
                self._on_design_changed(pick)

        run_in_background(self, lambda: self._catalog.get_designs(), done)

    def _on_design_changed(self, _index: int) -> None:
        design = self.selected_design
        if design is not None:
            self._load_branches(design.id)

    def _load_branches(self, design_id: str, prefer_change_order_id: Optional[str] = None) -> None:
        self._branch.clear()
        self._choices = []

        def done(choices, error):
            if error is not None:
                self._logger.error("Branch load failed", error)
                self._status.show_error(str(error))
                return
            selectable = [c for c in choices if c.selectable]
            self._choices = selectable
            self._branch.clear()
            for c in selectable:
                self._branch.addItem(c.display)
            pick = 0
            if prefer_change_order_id:
                pick = next((i for i, c in enumerate(selectable) if c.change_order_id == prefer_change_order_id), 0)
            if selectable:
                self._branch.setCurrentIndex(pick)
                self._status.clear_status()
            else:
                self._status.show_error("This design has no editable target — create an ECO to add parts.")

        run_in_background(self, lambda: self._catalog.get_branch_choices(design_id), done)

    def _on_new_eco(self) -> None:
        design = self.selected_design
        if design is None:
            self._status.show_error("Pick a design first.")
            return
        dlg = NewEcoDialog(self)
        if dlg.exec() != QtWidgets.QDialog.DialogCode.Accepted:
            return
        title, eco_type, desc = dlg.eco_title, dlg.eco_type, dlg.eco_description
        self._new_eco.setEnabled(False)

        def work():
            # POST /change-orders, not /items: an ECO is created against the
            # designs it affects, and the items route refuses ChangeOrder.
            # No branchId either - the ECO branch comes with the design link.
            return self._api.create_change_order(CreateChangeOrderRequest(
                design_ids=[design.id], name=title, change_type=eco_type,
                description=desc or None, reason_for_change=desc or None))

        def done(eco, error):
            self._new_eco.setEnabled(True)
            if error is not None:
                self._logger.error("ECO creation failed", error)
                self._status.show_error(f"ECO creation failed: {error}")
                return
            self._catalog.invalidate_branches(design.id)
            self._load_branches(design.id, prefer_change_order_id=eco.id)
            self._status.show_info(f"Created {eco.item_number}.")

        run_in_background(self, work, done)

    def _on_create(self) -> None:
        if self.selected_design is None:
            self._status.show_error("Pick a design.")
            return
        branch = self.selected_branch
        if branch is None:
            self._status.show_error("Pick where the work goes.")
            return
        if not self.item_name:
            self._status.show_error("Enter a name.")
            return
        if not self._auto_number.isChecked() and not self._item_number.text().strip():
            self._status.show_error("Enter an item number or switch to Auto.")
            return
        if branch.change_order_id and not branch.branch_id:
            self._status.show_error(f"{branch.change_order_number} has no branch yet — check an existing item "
                                    f"out onto it first, or use a workspace.")
            return
        self.accept()
