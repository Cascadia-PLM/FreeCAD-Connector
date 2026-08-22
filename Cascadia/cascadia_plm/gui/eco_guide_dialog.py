"""The guided "changes need a change order" flow (port of EcoGuideDialog, plan section 1.6).

Pick an open ECO that still accepts scope, create a new one, or use a
workspace branch. Returns either a change_order_id (checkout goes through the
one-call ECO primitive) or a workspace branch_id.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import List, Optional

from ..plm.client import CascadiaApiClient
from ..plm.logger import Logger
from ..plm.models import CreateChangeOrderRequest
from .async_task import run_in_background
from .new_eco_dialog import NewEcoDialog
from .qt import QtCore, QtWidgets, main_window
from .text_prompt import TextPromptDialog


@dataclass
class _Choice:
    title: str
    subtitle: str
    change_order_id: Optional[str] = None
    change_order_number: Optional[str] = None
    workspace_branch_id: Optional[str] = None


class EcoGuideDialog(QtWidgets.QDialog):
    def __init__(self, api: CascadiaApiClient, logger: Logger, design_id: str, item_label: str,
                 header_override: Optional[str] = None, parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(parent or main_window())
        self._api = api
        self._logger = logger
        self._design_id = design_id
        self._choices: List[_Choice] = []

        self.selected_change_order_id: Optional[str] = None
        self.selected_change_order_number: Optional[str] = None
        self.selected_workspace_branch_id: Optional[str] = None

        self.setWindowTitle("Change Order Required")
        self.resize(540, 440)
        layout = QtWidgets.QVBoxLayout(self)
        header = QtWidgets.QLabel(header_override or
                                  f"{item_label} is Released — changes must go through a change order "
                                  f"(or a personal workspace).")
        header.setWordWrap(True)
        layout.addWidget(header)
        layout.addWidget(QtWidgets.QLabel("Open change orders accepting changes:"))
        self._list = QtWidgets.QListWidget()
        self._list.itemDoubleClicked.connect(lambda _i: self._on_ok())
        layout.addWidget(self._list, 1)

        actions = QtWidgets.QHBoxLayout()
        self._new_eco = QtWidgets.QPushButton("New ECO…")
        self._new_eco.clicked.connect(self._on_new_eco)
        self._new_ws = QtWidgets.QPushButton("New Workspace…")
        self._new_ws.clicked.connect(self._on_new_workspace)
        self._status = QtWidgets.QLabel("")
        self._status.setStyleSheet("color: gray;")
        self._status.setWordWrap(True)
        actions.addWidget(self._new_eco)
        actions.addWidget(self._new_ws)
        actions.addWidget(self._status, 1)
        layout.addLayout(actions)

        row = QtWidgets.QHBoxLayout()
        row.addStretch(1)
        ok = QtWidgets.QPushButton("Check out on this ECO")
        ok.setDefault(True)
        ok.clicked.connect(self._on_ok)
        cancel = QtWidgets.QPushButton("Cancel")
        cancel.clicked.connect(self.reject)
        row.addWidget(ok)
        row.addWidget(cancel)
        layout.addLayout(row)

        self._load()

    def _load(self) -> None:
        self._status.setText("Loading change orders…")

        def work():
            return self._api.get_editable_change_orders(self._design_id), self._api.get_branches(self._design_id)

        def done(result, error):
            if error is not None:
                self._logger.error("ECO guide load failed", error)
                self._status.setText(str(error))
                return
            editable, branches = result
            choices = [_Choice(title=f"{e.item_number} — {e.name}", subtitle=f"State: {e.state or 'Draft'}",
                               change_order_id=e.id, change_order_number=e.item_number) for e in editable]
            for ws in branches:
                if ws.branch_type == "workspace" and not ws.is_archived and not ws.is_locked:
                    choices.append(_Choice(title=ws.name, subtitle="Personal workspace branch (convert to ECO later)",
                                           workspace_branch_id=ws.id))
            self._choices = choices
            self._list.clear()
            for c in choices:
                item = QtWidgets.QListWidgetItem(f"{c.title}\n    {c.subtitle}")
                item.setSizeHint(QtCore.QSize(0, 40))
                self._list.addItem(item)
            if choices:
                self._list.setCurrentRow(0)
            self._status.setText("No open change orders — create one below." if not choices else "")

        run_in_background(self, work, done)

    def _on_new_eco(self) -> None:
        dlg = NewEcoDialog(self)
        if dlg.exec() != QtWidgets.QDialog.DialogCode.Accepted:
            return
        title, eco_type, desc = dlg.eco_title, dlg.eco_type, dlg.eco_description
        self._status.setText("Creating ECO…")
        self._new_eco.setEnabled(False)

        def work():
            # POST /change-orders, not /items: the ECO is created against the
            # designs it affects (the items route refuses ChangeOrder).
            return self._api.create_change_order(CreateChangeOrderRequest(
                design_ids=[self._design_id], name=title, change_type=eco_type,
                description=desc or None, reason_for_change=desc or None))

        def done(eco, error):
            if error is not None:
                self._logger.error("ECO creation failed", error)
                self._status.setText(f"ECO creation failed: {error}")
                self._new_eco.setEnabled(True)
                return
            self.selected_change_order_id = eco.id
            self.selected_change_order_number = eco.item_number
            self.accept()

        run_in_background(self, work, done)

    def _on_new_workspace(self) -> None:
        dlg = TextPromptDialog("New Workspace", "Workspace name:", self)
        if dlg.exec() != QtWidgets.QDialog.DialogCode.Accepted or not dlg.value.strip():
            return
        name = dlg.value.strip()
        self._new_ws.setEnabled(False)
        self._status.setText("Creating workspace…")

        def work():
            ws = self._api.create_workspace(self._design_id, name)
            branch_id = ws.branch_id
            if not branch_id:  # the create response carries the branch NAME; resolve it to the id
                branches = self._api.get_branches(self._design_id)
                branch_id = next((b.id for b in branches if b.name == ws.branch_name), None)
            return branch_id

        def done(branch_id, error):
            if error is not None:
                self._logger.error("Workspace creation failed", error)
                self._status.setText(f"Workspace creation failed: {error}")
                self._new_ws.setEnabled(True)
                return
            if not branch_id:
                self._status.setText("Workspace created, but its branch could not be resolved.")
                self._new_ws.setEnabled(True)
                return
            self.selected_workspace_branch_id = branch_id
            self.accept()

        run_in_background(self, work, done)

    def _on_ok(self) -> None:
        i = self._list.currentRow()
        if not (0 <= i < len(self._choices)):
            self._status.setText("Select a change order or workspace (or create a new ECO).")
            return
        c = self._choices[i]
        self.selected_change_order_id = c.change_order_id
        self.selected_change_order_number = c.change_order_number
        self.selected_workspace_branch_id = c.workspace_branch_id
        self.accept()
