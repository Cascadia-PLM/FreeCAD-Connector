"""Where the active document stands (port of StatusDialog): item identity,
revision, state, branch context, reservation holder, local freshness, and the
item's file list. Single-document view."""
from __future__ import annotations

from typing import Optional

from ..plm.client import CascadiaApiClient
from ..plm.pdm_workflows import ResolvedDocument
from .qt import QtWidgets, ask_yes_no, main_window, open_url
from .widgets import fill_table, make_table


def _format_size(n: int) -> str:
    if n >= 1024 * 1024:
        return f"{n / (1024 * 1024):.1f} MB"
    if n >= 1024:
        return f"{n / 1024:.1f} KB"
    return f"{n} B"


class StatusDialog(QtWidgets.QDialog):
    def __init__(self, api: CascadiaApiClient, resolved: ResolvedDocument,
                 parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(parent or main_window())
        self._api = api
        self._resolved = resolved
        self.unlink_requested = False

        self.setWindowTitle("Cascadia Status")
        self.resize(660, 520)
        layout = QtWidgets.QVBoxLayout(self)

        box = QtWidgets.QFrame()
        box.setStyleSheet("QFrame { background: #F0F4F8; border-radius: 3px; }")
        grid = QtWidgets.QFormLayout(box)
        item, link = resolved.item, resolved.link
        grid.addRow(_bold("Item:"), QtWidgets.QLabel(
            f"{item.item_number} — {item.name}" if item else f"{link.item_number or link.item_id} (server item not found)"))
        grid.addRow(_bold("Revision:"), QtWidgets.QLabel(item.display_revision(resolved.eco_number) if item else "—"))
        grid.addRow(_bold("State:"), QtWidgets.QLabel((item.state if item else None) or "—"))
        code = resolved.context.design_code or ""
        branch_label = (f"{code} · {resolved.eco_number}" if resolved.eco_number
                        else f"{code} · main" if link.branch_id is None else f"{code} · branch")
        grid.addRow(_bold("Context:"), QtWidgets.QLabel(branch_label))
        holder = resolved.edit_context.checked_out_by if resolved.edit_context else None
        grid.addRow(_bold("Reservation:"), QtWidgets.QLabel(
            "Checked out by me" if resolved.checked_out_by_me else f"Checked out by {holder}" if holder else "Available"))
        grid.addRow(_bold("Local file:"), QtWidgets.QLabel(
            ("modified locally" if resolved.locally_modified else "unchanged locally")
            + (" · server has a NEWER version" if resolved.server_file_newer else " · up to date with server")))
        layout.addWidget(box)

        layout.addWidget(QtWidgets.QLabel("Files on the item:"))
        self._files = make_table(["File", "Category", "Ver", "Size", "Lock"], stretch_column=0)
        files = sorted([f for f in resolved.files if f.is_latest_version], key=lambda f: not f.is_primary_model)
        fill_table(self._files, [[f.display_name + (" (primary)" if f.is_primary_model else ""),
                                  f.file_category or "", f.file_version, _format_size(f.file_size),
                                  "locked" if f.is_checked_out else ""] for f in files])
        layout.addWidget(self._files, 1)

        bottom = QtWidgets.QHBoxLayout()
        self._status = QtWidgets.QLabel("")
        self._status.setStyleSheet("color: gray;")
        bottom.addWidget(self._status, 1)
        web = QtWidgets.QPushButton("Open in Web")
        web.clicked.connect(self._open_web)
        unlink = QtWidgets.QPushButton("Unlink…")
        unlink.clicked.connect(self._unlink)
        close = QtWidgets.QPushButton("Close")
        close.clicked.connect(self.reject)
        bottom.addWidget(web)
        bottom.addWidget(unlink)
        bottom.addWidget(close)
        layout.addLayout(bottom)

    def _open_web(self) -> None:
        item = self._resolved.item
        if item is None:
            return
        base = "documents" if item.item_type == "Document" else "parts"
        open_url(f"{self._api.base_url}/{base}/{item.id}")

    def _unlink(self) -> None:
        if not ask_yes_no("Remove the Cascadia link from this document?\n\nThe item in Cascadia is not affected; "
                          "only the local link is cleared.", self, "Unlink", default_yes=False):
            return
        self.unlink_requested = True
        self.accept()


def _bold(text: str) -> QtWidgets.QLabel:
    lbl = QtWidgets.QLabel(text)
    f = lbl.font()
    f.setBold(True)
    lbl.setFont(f)
    return lbl
