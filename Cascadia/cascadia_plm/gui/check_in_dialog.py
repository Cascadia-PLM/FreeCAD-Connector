"""Check-in options collector (port of CheckInDialog). The controller runs the ordered protocol after OK."""
from __future__ import annotations

from typing import Optional

from .qt import QtWidgets, main_window
from .widgets import StatusLabel


class CheckInDialog(QtWidgets.QDialog):
    def __init__(self, context_label: str, sync_props: bool, export_step: bool, thumbnail: bool,
                 parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(parent or main_window())
        self.setWindowTitle("Check In")
        self.setMinimumWidth(480)
        layout = QtWidgets.QVBoxLayout(self)

        ctx = QtWidgets.QLabel(context_label)
        ctx.setWordWrap(True)
        ctx.setStyleSheet("background: #F0F4F8; color: #334455; padding: 8px; border-radius: 3px;")
        layout.addWidget(ctx)

        layout.addWidget(QtWidgets.QLabel("Check-in comment (becomes the commit message)"))
        self._message = QtWidgets.QPlainTextEdit()
        self._message.setFixedHeight(70)
        layout.addWidget(self._message)

        line = QtWidgets.QFrame()
        line.setFrameShape(QtWidgets.QFrame.Shape.HLine)
        layout.addWidget(line)
        self._upload_file = QtWidgets.QCheckBox("Upload new file version")
        self._upload_file.setChecked(True)
        self._sync_props = QtWidgets.QCheckBox("Sync properties")
        self._sync_props.setChecked(sync_props)
        self._export_step = QtWidgets.QCheckBox("Export STEP for the web 3D viewer")
        self._export_step.setChecked(export_step)
        self._thumbnail = QtWidgets.QCheckBox("Upload preview thumbnail")
        self._thumbnail.setChecked(thumbnail)
        self._keep = QtWidgets.QCheckBox("Keep checked out (upload a version, keep editing)")
        for w in (self._upload_file, self._sync_props, self._export_step, self._thumbnail, self._keep):
            layout.addWidget(w)

        self._status = StatusLabel()
        layout.addWidget(self._status)

        row = QtWidgets.QHBoxLayout()
        row.addStretch(1)
        ok = QtWidgets.QPushButton("Check In")
        ok.setDefault(True)
        ok.clicked.connect(self._on_ok)
        cancel = QtWidgets.QPushButton("Cancel")
        cancel.clicked.connect(self.reject)
        row.addWidget(ok)
        row.addWidget(cancel)
        layout.addLayout(row)
        self._message.setFocus()

    @property
    def commit_message(self) -> str:
        return self._message.toPlainText().strip()

    @property
    def upload_file(self) -> bool:
        return self._upload_file.isChecked()

    @property
    def sync_props(self) -> bool:
        return self._sync_props.isChecked()

    @property
    def export_step(self) -> bool:
        return self._export_step.isChecked()

    @property
    def upload_thumbnail(self) -> bool:
        return self._thumbnail.isChecked()

    @property
    def keep_checked_out(self) -> bool:
        return self._keep.isChecked()

    def _on_ok(self) -> None:
        if not self.commit_message:
            self._status.show_error("Enter a check-in comment.")
            return
        self.accept()
