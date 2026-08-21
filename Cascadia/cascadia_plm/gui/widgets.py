"""Small shared Qt helpers: read-only result tables and a status label."""
from __future__ import annotations

from typing import Any, List, Optional, Sequence

from .qt import QtCore, QtWidgets

Qt = QtCore.Qt


def make_table(headers: Sequence[str], stretch_column: int = -1) -> QtWidgets.QTableWidget:
    table = QtWidgets.QTableWidget(0, len(headers))
    table.setHorizontalHeaderLabels(list(headers))
    table.verticalHeader().setVisible(False)
    table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
    table.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.SingleSelection)
    table.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
    table.setAlternatingRowColors(True)
    table.setSortingEnabled(False)
    header = table.horizontalHeader()
    header.setSectionResizeMode(QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
    if stretch_column >= 0:
        header.setSectionResizeMode(stretch_column, QtWidgets.QHeaderView.ResizeMode.Stretch)
    header.setStretchLastSection(stretch_column < 0)
    return table


def fill_table(table: QtWidgets.QTableWidget, rows: List[Sequence[Any]], payloads: Optional[List[Any]] = None) -> None:
    table.setRowCount(0)
    table.setRowCount(len(rows))
    for r, values in enumerate(rows):
        for c, value in enumerate(values):
            item = QtWidgets.QTableWidgetItem("" if value is None else str(value))
            if c == 0 and payloads is not None:
                item.setData(Qt.ItemDataRole.UserRole, r)
            table.setItem(r, c, item)
    table._cascadia_payloads = payloads or []  # type: ignore[attr-defined]


def selected_payload(table: QtWidgets.QTableWidget) -> Any:
    rows = table.selectionModel().selectedRows() if table.selectionModel() else []
    if not rows:
        return None
    idx = rows[0].row()
    payloads = getattr(table, "_cascadia_payloads", [])
    return payloads[idx] if 0 <= idx < len(payloads) else None


def select_row(table: QtWidgets.QTableWidget, row: int) -> None:
    if 0 <= row < table.rowCount():
        table.selectRow(row)


class StatusLabel(QtWidgets.QLabel):
    def __init__(self, parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(parent)
        self.setWordWrap(True)
        self.setVisible(False)

    def show_error(self, text: str) -> None:
        self.setStyleSheet("color: firebrick;")
        self.setText(text)
        self.setVisible(bool(text))

    def show_info(self, text: str) -> None:
        self.setStyleSheet("color: gray;")
        self.setText(text)
        self.setVisible(bool(text))

    def clear_status(self) -> None:
        self.setText("")
        self.setVisible(False)
