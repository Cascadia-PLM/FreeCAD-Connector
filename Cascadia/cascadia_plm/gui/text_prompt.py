"""One-line text prompt (port of TextPromptDialog)."""
from __future__ import annotations

from typing import Optional

from .qt import QtWidgets, main_window


class TextPromptDialog(QtWidgets.QDialog):
    def __init__(self, title: str, prompt: str, parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(parent or main_window())
        self.setWindowTitle(title)
        self.setMinimumWidth(380)
        layout = QtWidgets.QVBoxLayout(self)
        layout.addWidget(QtWidgets.QLabel(prompt))
        self._value = QtWidgets.QLineEdit()
        layout.addWidget(self._value)
        buttons = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.StandardButton.Ok
                                             | QtWidgets.QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self._value.setFocus()

    @property
    def value(self) -> str:
        return self._value.text()
