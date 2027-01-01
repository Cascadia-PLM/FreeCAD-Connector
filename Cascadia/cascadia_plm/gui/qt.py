"""PySide shim + tiny message-box helpers.

FreeCAD ships a ``PySide`` package that forwards to whichever binding it was
built with (PySide6 on FreeCAD 1.x). Importing through it keeps us portable.
"""
from __future__ import annotations

import contextlib
import webbrowser
from typing import Iterator, Optional

from PySide import QtCore, QtGui, QtWidgets  # noqa: F401  (re-exported)

Qt = QtCore.Qt
APP_TITLE = "Cascadia PLM"


def main_window() -> Optional[QtWidgets.QWidget]:
    try:
        import FreeCADGui

        return FreeCADGui.getMainWindow()
    except Exception:  # noqa: BLE001
        return None


def info(message: str, parent: Optional[QtWidgets.QWidget] = None, title: str = APP_TITLE) -> None:
    QtWidgets.QMessageBox.information(parent or main_window(), title, message)


def warning(message: str, parent: Optional[QtWidgets.QWidget] = None, title: str = APP_TITLE) -> None:
    QtWidgets.QMessageBox.warning(parent or main_window(), title, message)


def error(message: str, parent: Optional[QtWidgets.QWidget] = None, title: str = APP_TITLE) -> None:
    QtWidgets.QMessageBox.critical(parent or main_window(), title, message)


def ask_yes_no(message: str, parent: Optional[QtWidgets.QWidget] = None, title: str = APP_TITLE,
               default_yes: bool = True) -> bool:
    box = QtWidgets.QMessageBox(parent or main_window())
    box.setIcon(QtWidgets.QMessageBox.Question)
    box.setWindowTitle(title)
    box.setText(message)
    box.setStandardButtons(QtWidgets.QMessageBox.Yes | QtWidgets.QMessageBox.No)
    box.setDefaultButton(QtWidgets.QMessageBox.Yes if default_yes else QtWidgets.QMessageBox.No)
    return box.exec() == QtWidgets.QMessageBox.Yes


def ask_ok_cancel(message: str, parent: Optional[QtWidgets.QWidget] = None, title: str = APP_TITLE) -> bool:
    box = QtWidgets.QMessageBox(parent or main_window())
    box.setIcon(QtWidgets.QMessageBox.Question)
    box.setWindowTitle(title)
    box.setText(message)
    box.setStandardButtons(QtWidgets.QMessageBox.Ok | QtWidgets.QMessageBox.Cancel)
    return box.exec() == QtWidgets.QMessageBox.Ok


def ask_yes_no_cancel(message: str, parent: Optional[QtWidgets.QWidget] = None, title: str = APP_TITLE,
                      icon: str = "question") -> str:
    """Returns "yes" | "no" | "cancel"."""
    box = QtWidgets.QMessageBox(parent or main_window())
    box.setIcon(QtWidgets.QMessageBox.Warning if icon == "warning" else QtWidgets.QMessageBox.Question)
    box.setWindowTitle(title)
    box.setText(message)
    box.setStandardButtons(QtWidgets.QMessageBox.Yes | QtWidgets.QMessageBox.No | QtWidgets.QMessageBox.Cancel)
    r = box.exec()
    if r == QtWidgets.QMessageBox.Yes:
        return "yes"
    if r == QtWidgets.QMessageBox.No:
        return "no"
    return "cancel"


@contextlib.contextmanager
def wait_cursor() -> Iterator[None]:
    QtWidgets.QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
    try:
        yield
    finally:
        QtWidgets.QApplication.restoreOverrideCursor()


def open_url(url: str) -> None:
    try:
        if not QtGui.QDesktopServices.openUrl(QtCore.QUrl(url)):
            webbrowser.open(url)
    except Exception:  # noqa: BLE001
        webbrowser.open(url)


def set_status_label(label: QtWidgets.QLabel, text: str, is_error: bool = True) -> None:
    label.setText(text)
    label.setStyleSheet("color: firebrick;" if is_error else "color: gray;")
    label.setVisible(bool(text))


def make_button_row(*buttons: QtWidgets.QWidget, leading: Optional[QtWidgets.QWidget] = None) -> QtWidgets.QHBoxLayout:
    row = QtWidgets.QHBoxLayout()
    if leading is not None:
        row.addWidget(leading)
    row.addStretch(1)
    for b in buttons:
        row.addWidget(b)
    return row
