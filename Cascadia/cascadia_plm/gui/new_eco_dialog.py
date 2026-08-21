"""New change order (port of NewEcoDialog)."""
from __future__ import annotations

from typing import Optional

from .qt import QtWidgets, info, main_window


class NewEcoDialog(QtWidgets.QDialog):
    def __init__(self, parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(parent or main_window())
        self.setWindowTitle("New Change Order")
        self.setMinimumWidth(420)
        layout = QtWidgets.QVBoxLayout(self)
        layout.addWidget(QtWidgets.QLabel("Title"))
        self._title = QtWidgets.QLineEdit()
        layout.addWidget(self._title)
        layout.addWidget(QtWidgets.QLabel("Type"))
        self._type = QtWidgets.QComboBox()
        self._type.addItems(["ECO", "ECN", "Deviation", "MCO"])
        layout.addWidget(self._type)
        layout.addWidget(QtWidgets.QLabel("Reason / description"))
        self._description = QtWidgets.QPlainTextEdit()
        self._description.setFixedHeight(70)
        layout.addWidget(self._description)
        hint = QtWidgets.QLabel("The change order starts in Draft. Approvals and release happen in the Cascadia web app.")
        hint.setWordWrap(True)
        hint.setStyleSheet("color: gray;")
        layout.addWidget(hint)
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
        self._title.setFocus()

    @property
    def eco_title(self) -> str:
        return self._title.text().strip()

    @property
    def eco_type(self) -> str:
        return self._type.currentText() or "ECO"

    @property
    def eco_description(self) -> str:
        return self._description.toPlainText().strip()

    def _on_create(self) -> None:
        if not self.eco_title:
            info("Enter a title for the change order.", self, "New Change Order")
            return
        self.accept()
